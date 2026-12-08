from collections.abc import Callable

import discord
from discord import ui
from discord.ext import commands


class ActionConfirmation(ui.View):
    def __init__(self, author_id: int, permitted: Callable[[discord.Interaction], bool]):
        super().__init__(timeout=45)
        self.author_id = author_id
        self.permitted = permitted
        self.decision: bool | None = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.author_id and self.permitted(interaction) and self.decision is None:
            return True
        await interaction.response.send_message("Это подтверждение недоступно.", ephemeral=True)
        return False

    async def _finish(self, interaction: discord.Interaction, confirmed: bool) -> None:
        self.decision = confirmed
        try:
            await interaction.response.edit_message(content="Подтверждено." if confirmed else "Отменено.", view=None)
        except discord.HTTPException:
            self.decision = False
        finally:
            self.stop()

    @ui.button(label="Подтвердить", style=discord.ButtonStyle.danger)
    async def approve(self, interaction: discord.Interaction, button: ui.Button):
        await self._finish(interaction, True)

    @ui.button(label="Отменить", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: ui.Button):
        await self._finish(interaction, False)


async def confirm_action(
    ctx: commands.Context, summary: str, permitted: Callable[[discord.Interaction], bool]
) -> bool:
    view = ActionConfirmation(ctx.author.id, permitted)
    message = await ctx.send(summary, view=view, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
    if await view.wait():
        try:
            await message.edit(content="Подтверждение истекло. Действие не выполнено.", view=None)
        except discord.HTTPException:
            pass
    return view.decision is True
