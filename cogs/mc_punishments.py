import re
from dataclasses import dataclass
from enum import Enum


_TIMED_COMMANDS = {'ban': 'tempban', 'banip': 'tempipban', 'mute': 'tempmute', 'muteip': 'tempipmute'}
_PERMANENT_COMMANDS = {'ban': 'ban', 'banip': 'ipban', 'mute': 'mute', 'muteip': 'ipmute'}
_REMOVALS = {'unban', 'unbanip', 'unmute', 'unmuteip'}
_PERMANENT = {'permanent', 'perm', 'навсегда', 'бессрочно', '—'}
_UNITS = {
    's': 's', 'с': 's', 'second': 's', 'seconds': 's',
    'm': 'm', 'м': 'm', 'minute': 'm', 'minutes': 'm',
    'h': 'h', 'ч': 'h', 'hour': 'h', 'hours': 'h',
    'd': 'd', 'д': 'd', 'day': 'd', 'days': 'd',
    'w': 'w', 'н': 'w', 'week': 'w', 'weeks': 'w',
    'mo': 'mo', 'month': 'mo', 'months': 'mo', 'y': 'y', 'year': 'y', 'years': 'y',
}
_DURATION_TOKEN = re.compile(r'([0-9]{1,6}(?:[.,][0-9]{1,3})?)\s*([a-zа-я]+)')
_DURATION_HINT = 'Некорректный срок. Используйте, например, `7d`, `12h`, `30m`, `2w` или `навсегда`.'


class PunishmentDispatch(Enum):
    SENT = 'Команда отправлена'
    REJECTED = 'Отправка отклонена'
    UNKNOWN = 'Отправка не подтверждена'


@dataclass(frozen=True)
class ConsolePunishment:
    command: str
    target: str
    duration: str | None
    reason: str
    is_removal: bool


def _duration(raw: str) -> str | None:
    value = raw.casefold().strip().removeprefix('duration:')
    if not value or value in _PERMANENT:
        return None
    match = _DURATION_TOKEN.fullmatch(value)
    if not match or match[2] not in _UNITS or not any(ch in '123456789' for ch in match[1]):
        raise ValueError(_DURATION_HINT)
    return match[1].replace(',', '.') + _UNITS[match[2]]


def build_console_punishment(
    action: str, target: str, args: str = '', *, explicit_duration: str | None = None,
) -> ConsolePunishment:
    target = (target or '').strip()
    if not target or target.startswith('-') or not re.fullmatch(r'[A-Za-z0-9_.\-:]{1,64}', target):
        raise ValueError('Укажите корректный никнейм игрока или IP-адрес.')

    reason = re.sub(r'[\r\n;\x00-\x1f]+', ' ', args or '').strip()
    is_removal = action in _REMOVALS
    duration = None
    if is_removal:
        command = action
    else:
        if explicit_duration is not None:
            duration = _duration(explicit_duration)
        elif reason:
            first, _, remainder = reason.partition(' ')
            token = first.casefold()
            if token in _PERMANENT or token.startswith('duration:') or re.match(r'^[0-9]+(?:[.,][0-9]+)?[a-zа-я]', token):
                duration = _duration(first)
                reason = remainder.lstrip()
            elif re.fullmatch(r'[0-9]+(?:[.,][0-9]+)?', token):
                unit, _, rest = remainder.lstrip().partition(' ')
                if unit.casefold() in _UNITS:
                    duration = _duration(f'{first} {unit}')
                    reason = rest.lstrip()
                elif token.isdecimal():
                    raise ValueError(_DURATION_HINT)
        command = _TIMED_COMMANDS[action] if duration else _PERMANENT_COMMANDS[action]

    reason = reason[:160]
    parts = [command, target]
    if not is_removal:
        parts.append(duration or 'duration:permanent')
    if reason:
        parts.extend(('--', reason))
    return ConsolePunishment(' '.join(parts), target, duration, reason, is_removal)
