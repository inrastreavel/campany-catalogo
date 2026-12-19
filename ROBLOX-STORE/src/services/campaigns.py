from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone

import discord
from sqlalchemy import select, func, update

from src.models import Campaign, CampaignParticipant, CampaignWinner

log = logging.getLogger(__name__)


def campaign_embed(campaign: Campaign, participant_count: int) -> discord.Embed:
    embed = discord.Embed(
        title=f"🎁 SORTEIO — {campaign.item_name}"[:256],
        description=(
            f"**Prêmio:** {campaign.prize_text}\n\n"
            f"❤️ **Favoritos do item**\n**{campaign.favorite_count:,}**\n\n"
            f"🎯 **Meta de favoritos (opcional)**\n**{campaign.target_favorites:,}**\n\n"
            f"👥 **Participantes:** {participant_count:,}"
        ).replace(",", "."),
        color=0x5865F2,
        url=f"https://www.roblox.com/catalog/{campaign.asset_id}",
    )
    if campaign.thumbnail_url:
        embed.set_image(url=campaign.thumbnail_url)
    footer = f"Item Roblox: {campaign.asset_id} • Inscrição por declaração do participante"
    if not campaign.is_active:
        footer = f"ENCERRADA • {footer}"
    embed.set_footer(text=footer)
    return embed


async def participant_count(session, campaign_id: int) -> int:
    result = await session.execute(
        select(func.count(CampaignParticipant.id)).where(
            CampaignParticipant.campaign_id == campaign_id
        )
    )
    return int(result.scalar() or 0)


async def refresh_campaign_message(bot, campaign_id: int) -> bool:
    async with bot.db.sessions() as session:
        campaign = await session.get(Campaign, campaign_id)
        if campaign is None or not campaign.message_id:
            return False
        count = await participant_count(session, campaign_id)
        guild_id, channel_id, message_id = campaign.guild_id, campaign.channel_id, campaign.message_id
        embed = campaign_embed(campaign, count)

    guild = bot.get_guild(guild_id)
    if guild is None:
        return False
    channel = guild.get_channel(channel_id)
    if channel is None:
        try:
            channel = await guild.fetch_channel(channel_id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            return False
    try:
        message = await channel.fetch_message(message_id)
        await message.edit(embed=embed, view=CampaignPublicView(bot, campaign_id, campaign.asset_id))
        return True
    except discord.NotFound as exc:
        if exc.code != 10008:
            log.exception("Falha ao localizar painel da campanha %s", campaign_id)
            return False
        async with bot.db.sessions() as session:
            await session.execute(
                update(Campaign)
                .where(Campaign.id == campaign_id, Campaign.message_id == message_id)
                .values(message_id=None)
            )
            await session.commit()
        log.info("O Discord informou que a mensagem do painel da campanha %s foi removida.", campaign_id)
        return False
    except discord.HTTPException:
        log.exception("Falha ao atualizar painel da campanha %s", campaign_id)
        return False


class ClaimPrizeView(discord.ui.View):
    def __init__(self, bot, winner_id: int, expected_user_id: int):
        super().__init__(timeout=None)
        self.bot = bot
        self.winner_id = winner_id
        self.expected_user_id = expected_user_id
        button = discord.ui.Button(
            label="Confirmar que aceito o prêmio",
            style=discord.ButtonStyle.success,
            emoji="🎁",
            custom_id=f"campaign:claim:{winner_id}",
        )
        button.callback = self.claim
        self.add_item(button)

    async def claim(self, interaction: discord.Interaction):
        if interaction.user.id != self.expected_user_id:
            await interaction.response.send_message(
                "Este botão pertence a outro participante.", ephemeral=True
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        async with self.bot.db.sessions() as session:
            winner = await session.get(CampaignWinner, self.winner_id, with_for_update=True)
            if winner is None or winner.status != "pending":
                await interaction.followup.send(
                    "Esta convocação não está mais disponível.", ephemeral=True
                )
                return
            now = datetime.now(timezone.utc)
            deadline = winner.response_deadline
            if deadline.tzinfo is None:
                deadline = deadline.replace(tzinfo=timezone.utc)
            if now > deadline:
                winner.status = "expired"
                await session.commit()
                await interaction.followup.send(
                    "O prazo para confirmar o prêmio terminou. Entre em contato com a organização.",
                    ephemeral=True,
                )
                return
            winner.status = "confirmed"
            winner.responded_at = now
            campaign_id = winner.campaign_id
            position = winner.position
            await session.commit()

        await interaction.followup.send(
            f"🎉 Confirmação recebida! Você aceitou o **{position}º lugar**. "
            "A organização entrará em contato para entregar o prêmio.",
            ephemeral=True,
        )
        try:
            async with self.bot.db.sessions() as session:
                campaign = await session.get(Campaign, campaign_id)
                channel_id = campaign.channel_id if campaign else None
                guild_id = campaign.guild_id if campaign else None
            guild = self.bot.get_guild(guild_id) if guild_id else None
            channel = guild.get_channel(channel_id) if guild and channel_id else None
            if channel:
                await channel.send(
                    f"🎉 <@{interaction.user.id}> confirmou o prêmio do **{position}º lugar**."
                )
        except Exception:
            log.exception("Não foi possível anunciar confirmação do vencedor")


class CampaignPublicView(discord.ui.View):
    def __init__(self, bot, campaign_id: int, asset_id: int):
        super().__init__(timeout=None)
        self.bot = bot
        self.campaign_id = campaign_id
        self.add_item(discord.ui.Button(
            label="Favoritar no Roblox",
            emoji="❤️",
            style=discord.ButtonStyle.link,
            url=f"https://www.roblox.com/catalog/{asset_id}",
            row=0,
        ))
        join = discord.ui.Button(
            label="Já favoritei — participar",
            emoji="✅",
            style=discord.ButtonStyle.success,
            custom_id=f"campaign:{campaign_id}:join",
            row=0,
        )
        join.callback = self.join
        self.add_item(join)
        participants = discord.ui.Button(
            label="Ver participantes",
            emoji="👥",
            style=discord.ButtonStyle.secondary,
            custom_id=f"campaign:{campaign_id}:participants",
            row=1,
        )
        participants.callback = self.show_participants
        self.add_item(participants)
    async def join(self, interaction: discord.Interaction):
        """Register the Discord member immediately; no Roblox API lookup is performed."""
        if not interaction.guild_id:
            await interaction.response.send_message(
                "Use este botão dentro do servidor.", ephemeral=True
            )
            return
        if interaction.user.bot:
            await interaction.response.send_message(
                "Contas de bot não podem participar do sorteio.", ephemeral=True
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        discord_user_id = int(interaction.user.id)
        display_name = str(
            getattr(interaction.user, "display_name", None)
            or getattr(interaction.user, "global_name", None)
            or interaction.user.name
        )[:30]

        try:
            async with self.bot.db.sessions() as session:
                campaign = await session.get(Campaign, self.campaign_id)
                if campaign is None or not campaign.is_active:
                    await interaction.followup.send(
                        "Esta campanha não está mais recebendo participantes.",
                        ephemeral=True,
                    )
                    return

                existing = await session.execute(
                    select(CampaignParticipant).where(
                        CampaignParticipant.campaign_id == self.campaign_id,
                        CampaignParticipant.discord_user_id == discord_user_id,
                    )
                )
                if existing.scalar_one_or_none():
                    await interaction.followup.send(
                        "Você já está na lista de participantes desta campanha.",
                        ephemeral=True,
                    )
                    return

                # roblox_user_id is NOT NULL in existing production databases.
                # Negative Discord IDs act as an internal unique sentinel, so
                # this flow needs no schema migration and cannot collide with
                # real positive Roblox user IDs.
                session.add(CampaignParticipant(
                    campaign_id=self.campaign_id,
                    guild_id=campaign.guild_id,
                    discord_user_id=discord_user_id,
                    roblox_user_id=-discord_user_id,
                    roblox_username=display_name,
                ))
                await session.commit()
        except IntegrityError:
            # A simultaneous double-click is safely rejected by DB constraints.
            await interaction.followup.send(
                "Você já está na lista de participantes desta campanha.",
                ephemeral=True,
            )
            return
        except Exception:
            log.exception(
                "Erro ao registrar participante Discord na campanha %s",
                self.campaign_id,
            )
            await interaction.followup.send(
                "Não consegui salvar sua participação. Tente novamente em instantes.",
                ephemeral=True,
            )
            return

        await refresh_campaign_message(self.bot, self.campaign_id)
        await interaction.followup.send(
            "✅ **Participação registrada!**\n"
            f"Conta Discord: <@{discord_user_id}>\n"
            "Você já está na lista de participantes. Boa sorte!",
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions(users=False),
        )

    async def show_participants(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with self.bot.db.sessions() as session:
            result = await session.execute(
                select(CampaignParticipant)
                .where(CampaignParticipant.campaign_id == self.campaign_id)
                .order_by(CampaignParticipant.joined_at)
            )
            rows = list(result.scalars().all())

        if not rows:
            await interaction.followup.send(
                "Ainda não há participantes confirmados.", ephemeral=True
            )
            return

        lines = []
        for index, row in enumerate(rows[:40], start=1):
            # Current self-registration displays only the Discord account.
            # Older manually-added Roblox-only rows keep their legacy username.
            if row.discord_user_id is not None:
                entry = f"`{index}.` <@{row.discord_user_id}>"
            else:
                entry = f"`{index}.` **{discord.utils.escape_markdown(row.roblox_username)}**"
            lines.append(entry)
        if len(rows) > 40:
            lines.append(f"... e mais {len(rows) - 40} participantes.")

        embed = discord.Embed(
            title=f"👥 Participantes — {len(rows)}",
            description="\n".join(lines)[:4000],
            color=0x5865F2,
        )
        await interaction.followup.send(
            embed=embed,
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions(users=False),
        )


async def draw_campaign(bot, campaign_id: int) -> str:
    import secrets

    async with bot.db.sessions() as session:
        campaign = await session.get(Campaign, campaign_id, with_for_update=True)
        if campaign is None or not campaign.is_active:
            return "A campanha não está ativa."
        already_drawn = await session.execute(
            select(func.count(CampaignWinner.id)).where(
                CampaignWinner.campaign_id == campaign_id,

            )
        )
        if (already_drawn.scalar() or 0) > 0:
            return "O sorteio já foi realizado. Use Sortear substituto para escolher as posições que deseja refazer."

        participants_result = await session.execute(
            select(CampaignParticipant).where(CampaignParticipant.campaign_id == campaign_id)
        )
        participants = list(participants_result.scalars().all())
        excluded_result = await session.execute(
            select(CampaignWinner.participant_id).where(CampaignWinner.campaign_id == campaign_id)
        )
        excluded = set(excluded_result.scalars().all())
        eligible = [participant for participant in participants if participant.id not in excluded]
        if len(eligible) < campaign.winner_count:
            return (
                f"Participantes elegíveis insuficientes. Disponíveis: **{len(eligible)}**; "
                f"vagas solicitadas: **{campaign.winner_count}**."
            )

        selected = secrets.SystemRandom().sample(eligible, campaign.winner_count)
        deadline_minutes = campaign.response_timeout_minutes
        channel_id = campaign.channel_id
        item_name = campaign.item_name
        prize_text = campaign.prize_text
        created = []
        now = datetime.now(timezone.utc)
        for position, participant in enumerate(selected, start=1):
            winner = CampaignWinner(
                campaign_id=campaign_id,
                participant_id=participant.id,
                position=position,
                attempt=1,
                status="pending",
                drawn_at=now,
                response_deadline=now + timedelta(minutes=deadline_minutes),
            )
            session.add(winner)
            await session.flush()
            created.append((
                winner.id,
                participant.discord_user_id,
                participant.roblox_username,
                position,
            ))
        await session.commit()

    winner_lines = [
        (
            f"**{position}º lugar:** <@{discord_user_id}>"
            if discord_user_id is not None
            else f"**{position}º lugar:** `{discord.utils.escape_markdown(username)}`"
        )
        for _winner_id, discord_user_id, username, position in created
    ]
    anuncio = await publicar_resultado(bot, campaign_id, {w[0] for w in created}, inicial=True)

    # Self-registered Discord participants receive a direct winner notification.
    # Legacy Roblox-only entries remain eligible but have no Discord DM target.
    for winner_id, discord_user_id, username, position in created:
        if discord_user_id is None:
            continue
        try:
            user = await bot.fetch_user(discord_user_id)
            await user.send(
                f"🎉 Você foi sorteado(a) em **{position}º lugar** na campanha **{item_name}**!\n"
                f"**Conta Discord:** {username}\n**Prêmio:** {prize_text}\n"
                f"Você tem **{deadline_minutes} minutos** para confirmar o recebimento do prêmio.",
                view=ClaimPrizeView(bot, winner_id, discord_user_id),
            )
        except (discord.Forbidden, discord.HTTPException):
            log.warning("Não foi possível enviar DM ao vencedor %s", discord_user_id)

    result = (
        f"🎉 Sorteio realizado! **{len(created)} ganhador(es)** selecionado(s).\n"
        + "\n".join(winner_lines)
    )
    return result + "\n" + anuncio


async def _nome_resultado(bot, guild, uid, salvo, roblox_id):
    nome = str(salvo or "").strip().replace("`", "").replace("\n", " ")[:40]
    if not uid:
        if roblox_id and roblox_id > 0:
            return f"[{discord.utils.escape_markdown(nome)}](https://www.roblox.com/users/{roblox_id}/profile) (Roblox)"
        return f"`{nome or 'Sem conta vinculada'}`"
    user = (guild.get_member(uid) if guild else None) or bot.get_user(uid)
    if not user:
        try:
            user = await asyncio.wait_for(bot.fetch_user(uid), 5)
        except (discord.HTTPException, asyncio.TimeoutError):
            user = None
    conta = getattr(user, "name", None)
    if isinstance(conta, str) and conta.strip():
        nome = "@" + conta
    if nome.strip("@ ") in ("", "usuário-desconhecido", "unknown-user"):
        nome = str(uid)
    return f"<@{uid}> · `{nome}`"


async def publicar_resultado(bot, campanha_id, novos, inicial=False):
    async with bot.db.sessions() as session:
        c = await session.get(Campaign, campanha_id)
        dados = (await session.execute(
            select(CampaignWinner, CampaignParticipant)
            .join(CampaignParticipant, CampaignParticipant.id == CampaignWinner.participant_id)
            .where(CampaignWinner.campaign_id == campanha_id)
            .order_by(CampaignWinner.position, CampaignWinner.attempt.desc())
        )).all()
        atuais = {}
        for w, p in dados:
            atuais.setdefault(w.position, (w.id, w.status, p.discord_user_id, p.roblox_username, p.roblox_user_id))
        guild_id, canal = c.guild_id, c.channel_id
        titulo, premio = c.item_name, c.prize_text
    if not atuais:
        return "Ainda não há resultado. Use Fazer sorteio."
    guild = bot.get_guild(guild_id)
    nomes = await asyncio.gather(*(
        _nome_resultado(bot, guild, uid, nome, rid)
        for _, _, uid, nome, rid in atuais.values()
    ))
    linhas, avisar = [], []
    for (pos, (wid, status, uid, _, _)), nome in zip(atuais.items(), nomes):
        marca = {"confirmed": " ✅ Confirmado", "expired": " · Prazo encerrado"}.get(status, "")
        if wid in novos and not inicial:
            marca += " 🔁 Novo"
        if uid and wid in novos:
            avisar.append(discord.Object(id=uid))
        linhas.append(f"**{pos}º lugar:** {nome}{marca}")
    cab = "RESULTADO DO SORTEIO" if inicial else "RESULTADO ATUALIZADO"
    topo = ("@here\n" if inicial else "") + f"🎉 **{cab} — {discord.utils.escape_mentions(titulo)}**\n🎁 **Prêmio:** {discord.utils.escape_mentions(premio)}\n\n"
    texto = topo + "\n".join(linhas)
    kwargs = {}
    if len(texto) > 2000:
        kwargs["embed"] = discord.Embed(description="\n".join(linhas), color=0x5865F2)
        texto = topo + " ".join(f"<@{u.id}>" for u in avisar)
    try:
        channel = bot.get_channel(canal) or await bot.fetch_channel(canal)
        await channel.send(texto, allowed_mentions=discord.AllowedMentions(
            everyone=inicial, users=avisar or False, roles=False, replied_user=False
        ), **kwargs)
    except discord.HTTPException:
        log.exception("Falha ao enviar resultado da campanha %s", campanha_id)
        return "Resultado salvo. Confira as permissões e use Republicar resultado."
    return "Resultado completo publicado no canal."


async def substituir_posicoes(bot, guild_id, campanha_id, entrada, incluir_confirmados=False):
    import re
    import secrets
    partes = re.split(r"[,;\s]+", str(entrada).strip())
    if not partes or any(not re.fullmatch(r"[0-9]{1,2}", s) for s in partes):
        return "Informe as posições separadas por vírgulas. Exemplo: 1, 3."
    posicoes = sorted(set(map(int, partes)))
    if len(posicoes) != len(partes) or not 1 <= posicoes[0] <= posicoes[-1] <= 20:
        return "Use posições diferentes, de 1 a 20."
    novos = []
    async with bot.db.sessions() as session:
        c = await session.get(Campaign, campanha_id, with_for_update=True)
        if not c or c.guild_id != guild_id or not c.is_active:
            return "Campanha inativa ou não encontrada neste servidor."
        anteriores = (await session.scalars(select(CampaignWinner).where(
            CampaignWinner.campaign_id == campanha_id
        ).order_by(CampaignWinner.attempt).with_for_update())).all()
        atuais = {w.position:w for w in anteriores}
        for pos in posicoes:
            if pos not in atuais:
                return f"O {pos}º lugar ainda não foi sorteado. Nenhuma alteração feita."
            if atuais[pos].status == "confirmed" and not incluir_confirmados:
                return (f"O {pos}º lugar já foi confirmado. Para substituir mesmo assim, "
                        "digite SIM no segundo campo ou ative incluir_confirmados no comando. "
                        "Nenhuma posição foi alterada.")
            if atuais[pos].status not in ("pending", "expired", "confirmed"):
                return f"O {pos}º lugar está encerrado. Nenhuma posição foi alterada."
        usados = {w.participant_id for w in anteriores}
        participantes = (await session.scalars(select(CampaignParticipant).where(
            CampaignParticipant.campaign_id == campanha_id
        ))).all()
        elegiveis = [p for p in participantes if p.id not in usados]
        if len(elegiveis) < len(posicoes):
            return f"Restam {len(elegiveis)} participantes elegíveis. Nenhuma alteração feita."
        agora = datetime.now(timezone.utc)
        minutos, premio, titulo = c.response_timeout_minutes, c.prize_text, c.item_name
        for pos, p in zip(posicoes, secrets.SystemRandom().sample(elegiveis, len(posicoes))):
            antes = atuais[pos]
            alterado = await session.execute(update(CampaignWinner).where(
                CampaignWinner.id == antes.id, CampaignWinner.status == antes.status
            ).values(status="replaced"))
            if alterado.rowcount != 1:
                await session.rollback()
                return "O resultado mudou. Confira a lista antes de tentar novamente."
            w = CampaignWinner(campaign_id=campanha_id, participant_id=p.id, position=pos,
                attempt=antes.attempt+1, status="pending", drawn_at=agora,
                response_deadline=agora+timedelta(minutes=minutos))
            session.add(w)
            await session.flush()
            novos.append((w.id,p.discord_user_id,pos))
        await session.commit()
    resultado = await publicar_resultado(bot, campanha_id, {n[0] for n in novos})
    async def avisar(wid, uid, pos):
        if not uid:
            return
        try:
            user = bot.get_user(uid) or await bot.fetch_user(uid)
            await user.send(f"🎉 Você foi sorteado(a) em **{pos}º lugar** na campanha **{titulo}**!\n🎁 **Prêmio:** {premio}\nVocê tem **{minutos} minutos** para confirmar.",
                            view=ClaimPrizeView(bot, wid, uid))
        except discord.HTTPException:
            log.warning("Não foi possível enviar DM ao ganhador %s", uid)
    await asyncio.gather(*(avisar(*n) for n in novos))
    return "🔁 Posições sorteadas: " + ", ".join(f"{p}º" for p in posicoes) + ". " + resultado


async def restore_campaign_views(bot):
    """
    Re-register persistent campaign components after every process restart.

    Include closed campaigns too: their old public messages may still contain
    buttons, and those buttons should answer "campaign closed" instead of
    producing Discord's generic "interaction failed" response.
    """
    async with bot.db.sessions() as session:
        campaigns_result = await session.execute(
            select(Campaign).where(Campaign.message_id.is_not(None)).order_by(Campaign.id)
        )
        campaigns = list(campaigns_result.scalars().all())

        winners_result = await session.execute(
            select(CampaignWinner, CampaignParticipant.discord_user_id)
            .join(CampaignParticipant, CampaignWinner.participant_id == CampaignParticipant.id)
            .where(
                CampaignWinner.status == "pending",
                CampaignParticipant.discord_user_id.is_not(None),
            )
        )
        winners = list(winners_result.all())

    restored_campaigns = 0
    failed_campaigns = 0
    for campaign in campaigns:
        try:
            view = CampaignPublicView(bot, campaign.id, campaign.asset_id)
            bot.add_view(view, message_id=int(campaign.message_id))
            restored_campaigns += 1
            log.info(
                "Painel persistente restaurado: campaign_id=%s message_id=%s "
                "guild_id=%s active=%s",
                campaign.id,
                campaign.message_id,
                campaign.guild_id,
                campaign.is_active,
            )
        except Exception:
            failed_campaigns += 1
            log.exception(
                "Falha ao restaurar interações do painel: campaign_id=%s message_id=%s",
                campaign.id,
                campaign.message_id,
            )

    restored_winners = 0
    failed_winners = 0
    for winner, discord_user_id in winners:
        try:
            view = ClaimPrizeView(bot, winner.id, discord_user_id)
            bot.add_view(view)
            restored_winners += 1
        except Exception:
            failed_winners += 1
            log.exception(
                "Falha ao restaurar botão de confirmação do vencedor: winner_id=%s",
                winner.id,
            )

    log.info(
        "Restauração de interações concluída: painéis=%s falhas_paineis=%s "
        "confirmações_pendentes=%s falhas_confirmações=%s",
        restored_campaigns,
        failed_campaigns,
        restored_winners,
        failed_winners,
    )
    return {
        "campaign_views": restored_campaigns,
        "campaign_view_errors": failed_campaigns,
        "winner_views": restored_winners,
        "winner_view_errors": failed_winners,
    }


async def consultar_favoritos(bot, asset_id):
    """Usa os detalhes do item quando o contador não responde."""
    try:
        count = await asyncio.wait_for(bot.roblox.get_favorite_count(asset_id, None), 12)
        if type(count) is int and count >= 0:
            return count
    except Exception:
        log.warning("Falha no contador do item %s", asset_id, exc_info=True)
    try:
        details = await asyncio.wait_for(bot.roblox.get_asset_details(asset_id), 12)
        count = details.get("favoriteCount")
        if type(count) is int and count >= 0:
            return count
    except Exception:
        log.warning("Falha nos detalhes do item %s", asset_id, exc_info=True)
    return None


async def atualizar_favoritos(bot, campaign_id, guild_id):
    async with bot.db.sessions() as session:
        campaign = await session.get(Campaign, campaign_id)
        if not campaign or not campaign.is_active or campaign.guild_id != guild_id:
            return "Campanha indisponível."
        asset_id = campaign.asset_id
        anterior = campaign.favorite_count
    count = await consultar_favoritos(bot, asset_id)
    if count is None:
        return f"Roblox indisponível. Último valor salvo para o item {asset_id}: {anterior}. Você pode sortear mesmo assim."
    async with bot.db.sessions() as session:
        change = await session.execute(update(Campaign).where(
            Campaign.id == campaign_id, Campaign.guild_id == guild_id,
            Campaign.is_active.is_(True), Campaign.asset_id == asset_id
        ).values(favorite_count=count))
        if change.rowcount != 1:
            return "A campanha mudou durante a consulta. Abra o painel novamente."
        await session.commit()
    ok = await refresh_campaign_message(bot, campaign_id)
    return (f"Item {asset_id} • **{count} favoritos** no Roblox (antes: {anterior}). "
            + ("Painel atualizado." if ok else "Contagem salva. Confira a mensagem e as permissões do bot.")
            + " A meta não bloqueia o sorteio.")


async def refresh_campaign_counts(bot):
    async with bot.db.sessions() as session:
        result = await session.execute(select(Campaign).where(Campaign.is_active.is_(True)))
        campaigns = list(result.scalars().all())

    log.info("Iniciando atualização de favoritos: campanhas_ativas=%s", len(campaigns))

    for index, campaign in enumerate(campaigns):
        asset_id = int(campaign.asset_id)
        try:
            log.info(
                "Consultando favoritos da campanha: campaign_id=%s asset_id=%s item=%s",
                campaign.id, asset_id, campaign.item_name,
            )
            count = await consultar_favoritos(bot, asset_id)

            if count is not None:
                async with bot.db.sessions() as session:
                    current = await session.get(Campaign, campaign.id)
                    if current is not None and current.is_active and current.asset_id == asset_id:
                        previous_count = current.favorite_count
                        current.favorite_count = count
                        await session.commit()
                        log.info(
                            "Contagem salva: campaign_id=%s asset_id=%s anterior=%s atual=%s",
                            campaign.id, asset_id, previous_count, count,
                        )
            else:
                log.warning(
                    "Sem nova contagem para campaign_id=%s asset_id=%s; mantendo último valor salvo",
                    campaign.id, asset_id,
                )

            async with bot.db.sessions() as session:
                winners_result = await session.execute(
                    select(CampaignWinner).where(
                        CampaignWinner.campaign_id == campaign.id,
                        CampaignWinner.status == "pending",
                    ).with_for_update()
                )
                now = datetime.now(timezone.utc)
                for winner in winners_result.scalars().all():
                    deadline = winner.response_deadline
                    if deadline.tzinfo is None:
                        deadline = deadline.replace(tzinfo=timezone.utc)
                    if now > deadline:
                        winner.status = "expired"
                await session.commit()

            updated = await refresh_campaign_message(bot, campaign.id)
            log.info(
                "Painel processado: campaign_id=%s asset_id=%s message_updated=%s",
                campaign.id, asset_id, updated,
            )
        except Exception:
            log.exception(
                "Falha isolada ao atualizar campanha: campaign_id=%s asset_id=%s",
                campaign.id, asset_id,
            )

        if index < len(campaigns) - 1:
            await asyncio.sleep(0.8)

    log.info("Atualização de favoritos concluída: campanhas_processadas=%s", len(campaigns))


