"""Skills: short procedures an agent loads only when a question needs them.

Each skill is one Markdown file in this folder, shaped like an Anthropic SKILL.md: a front matter with `name`, a `description` that starts with
"Use when", and `needs` (what the caller must hold for the skill to be of use: any, documents, data, documents+data), then the body. The server
instructions list every skill the caller may use (its catalog line); `load_skill(name)` returns the body. A tool result's `next` hint names a skill
when its situation shows in the result (see `nudge`)."""
import pathlib
import re

HERE = pathlib.Path(__file__).resolve().parent
def _parse(path):
    text = path.read_text()
    m = re.match(r'^---\n(.*?)\n---\n(.*)$', text, re.S)
    if not m:
        raise ValueError(f'{path.name}: no front matter')
    meta = {}
    for line in m.group(1).splitlines():
        k, _, v = line.partition(':')
        meta[k.strip()] = v.strip().strip('"')
    return {'name': meta['name'], 'description': meta['description'], 'needs': meta.get('needs', 'any'), 'body': m.group(2).strip()}


SKILLS = {s['name']: s for s in (_parse(p) for p in sorted(HERE.glob('*.md')))}


def usable(skill, documents, data):
    need = skill['needs']
    return (need == 'any' or (need == 'documents' and documents) or (need == 'data' and data)
            or (need == 'documents+data' and documents and data))


def available(documents, data):
    return [s for s in SKILLS.values() if usable(s, documents, data)]


def catalog(documents, data):
    """The skills section of the instructions: one line per skill the caller may use."""
    lines = [f"- `{s['name']}`: {s['description']}" for s in available(documents, data)]
    if not lines:
        return ''
    return ('## Skills\nMost questions need none of these. When one fits a situation you are in, call `load_skill` with its name once, '
            'then follow it.\n' + '\n'.join(lines) + '\n')


def nudge(name, why):
    """The words a tool result's `next` hint adds to name a skill."""
    return f" {why}: load_skill('{name}')." if name in SKILLS else ''


def load(name, documents, data):
    """What load_skill returns: the skill's steps, or what went wrong and the skills this caller may load."""
    s = SKILLS.get((name or '').strip().strip('`\'"'))
    names = [x['name'] for x in available(documents, data)]
    if not s:
        return {'error': f'no skill named {name!r}', 'available': names}
    if not usable(s, documents, data):
        return {'error': f"the skill {s['name']} needs access this credential does not have", 'available': names}
    return {'skill': s['name'], 'instructions': s['body'],
            'note': 'The server instructions still apply and win on conflict. Do not load this skill again in this conversation.'}
