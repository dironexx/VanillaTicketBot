import logging
import re
from pathlib import Path

import discord
from discord import ui

from config import Config
from design import AG, RulesLinkView


RULES_FILE = Path(__file__).resolve().parents[1] / 'docs' / 'SERVER_RULES.md'
_HEADING = re.compile(r'^## (?:(\d+(?:\.\d+)*)\. )?(.+)$', re.MULTILINE)
logger = logging.getLogger('VanillaBot.Rules')


def _load_rules() -> list[dict[str, str]]:
    try:
        text = RULES_FILE.read_text(encoding='utf-8')
    except (OSError, UnicodeError) as err:
        logger.warning('Локальный свод правил %s недоступен: %s. Оставляю ссылку на официальный сайт.', RULES_FILE, err)
        return []
    headings = list(_HEADING.finditer(text))
    return [
        {
            'id': heading[1] or '', 'title': heading[2],
            'text': text[heading.end():headings[index + 1].start() if index + 1 < len(headings) else len(text)].strip(),
        }
        for index, heading in enumerate(headings)
    ]


SERVER_RULES = _load_rules()


def build_rules_overview(guild: discord.Guild | None = None) -> discord.Embed:
    sections = [f"**{rule['id']}.** {rule['title']}" for rule in SERVER_RULES if rule['id'].isdigit()]
    icon_url = guild.icon.url if guild and guild.icon else None
    description = f'**[Открыть полный свод правил]({Config.RULES_URL})**'
    if sections:
        description += '\n\n' + '\n'.join(sections)
        description += '\n\nПоиск по номеру или теме: `/rule 2.5.1`, `/rule апелляция`.'
    else:
        description += '\n\nЛокальный поиск недоступен. Все пункты есть на сайте.'
    return AG.embed(
        title='Правила сервера • Vanilla Land',
        description=description + '\nОбращения принимаются через тикеты в #поддержка.',
        footer='Vanilla Land • Правила', footer_icon=icon_url, thumbnail=icon_url,
    )


def find_rules(query: str, rules: list[dict[str, str]]) -> list[dict[str, str]]:
    normalized = query.casefold().strip().replace('ё', 'е')
    number = re.fullmatch(r'(?:(?:пункт|п\.)\s*)?#?(\d+(?:\.\d+)*)\.?', normalized)
    if number:
        rule_id = number[1]
        return [rule for rule in rules if rule['text'] and (rule['id'] == rule_id or rule['id'].startswith(rule_id + '.'))]
    return [
        rule for rule in rules if rule['text'] and normalized in f"{rule['title']}\n{rule['text']}".casefold().replace('ё', 'е')
    ]


class RulesSearchView(RulesLinkView):
    def __init__(self, author_id: int, results: list[dict[str, str]]):
        super().__init__(timeout=180)
        self.author_id = author_id
        self.page = 0
        self.pages: list[tuple[str, str]] = []
        for rule in results:
            title = f"Пункт {rule['id']} — {rule['title']}" if rule['id'] else rule['title']
            text = rule['text']
            parent_id, separator, _ = rule['id'].rpartition('.')
            if separator and parent_id in ('2.5', '2.6'):
                common = next(entry['text'] for entry in SERVER_RULES if entry['id'] == parent_id)
                text = f'{text}\n\n{common}'
            while len(text) > 3800:
                boundary = text.rfind('\n', 2500, 3800)
                if boundary == -1:
                    boundary = 3800
                self.pages.append((title, text[:boundary].rstrip()))
                text = text[boundary:].lstrip('\n')
            self.pages.append((title, text))
        if len(self.pages) == 1:
            self.remove_item(self.previous_rule)
            self.remove_item(self.next_rule)
        self._update_buttons()

    def _update_buttons(self):
        self.previous_rule.disabled = self.page == 0
        self.next_rule.disabled = self.page == len(self.pages) - 1

    def build_embed(self) -> discord.Embed:
        title, text = self.pages[self.page]
        return AG.embed(title=title, description=text, footer=f'Vanilla Land • {self.page + 1}/{len(self.pages)}')

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.author_id:
            return True
        await interaction.response.send_message('Чтобы открыть свой поиск, используйте `/rule`.', ephemeral=True)
        return False

    @ui.button(label='Назад', style=discord.ButtonStyle.secondary, row=1)
    async def previous_rule(self, interaction: discord.Interaction, button: ui.Button):
        self.page = max(0, self.page - 1)
        self._update_buttons()
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    @ui.button(label='Далее', style=discord.ButtonStyle.primary, row=1)
    async def next_rule(self, interaction: discord.Interaction, button: ui.Button):
        self.page = min(len(self.pages) - 1, self.page + 1)
        self._update_buttons()
        await interaction.response.edit_message(embed=self.build_embed(), view=self)
