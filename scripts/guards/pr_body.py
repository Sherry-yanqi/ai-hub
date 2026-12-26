import os
import re
import subprocess
import sys


FIELDS = ('批次号', 'PR号', 'head SHA', 'CI结果', '测试原始输出', '截图')
NO_UI = '无前端改动（N/A）'
SCREENSHOT = re.compile(r'https?://[^\s)]+|[^\s/]+\.(?:png|jpe?g|webp|gif)\b', re.I)


def frontend_changed():
    base, head = os.getenv('BASE_SHA'), os.getenv('HEAD_SHA')
    if not base and not head and not os.getenv('GITHUB_ACTIONS'):
        return False
    if not all(re.fullmatch('[0-9a-f]{40}', sha or '') for sha in (base, head)):
        raise ValueError('missing or invalid PR revisions')
    paths = subprocess.check_output([
        'git', 'diff', '--name-only', '--no-renames', '-z', f'{base}...{head}', '--',
    ])
    return has_frontend(paths.split(b'\0'))


def has_frontend(paths):
    return any(path.startswith(b'tests/fixtures/visual-acceptance/') or
               path.lower().endswith((b'.html', b'.css', b'.js', b'.mjs', b'.ts', b'.tsx', b'.jsx', b'.vue'))
               for path in paths)


def errors(body, frontend):
    sections = {}
    current = None
    fence = None
    for raw in re.sub(r'<!--.*?(?:-->|\Z)', '', body, flags=re.S).splitlines():
        line = raw.strip()
        if fence:
            if line.startswith(fence) and not line.strip(fence[0]):
                fence = None
                continue
        elif marker := re.match(r'`{3,}|~{3,}', line):
            fence = marker.group()
            continue
        elif heading := re.fullmatch(r'#{1,6}\s+(.+)', line):
            current = heading.group(1)
            if current in FIELDS and current in sections:
                yield f'重复区块：{current}'
            sections[current] = []
            continue
        if current and line:
            sections[current].append(line)

    for field in FIELDS:
        value = '\n'.join(sections.get(field, []))
        if not value:
            yield f'缺失或为空：{field}'
        elif field == '截图' and not (value == NO_UI and not frontend):
            if not SCREENSHOT.search(value):
                yield '截图：请提供截图链接或截图文件清单'


def main():
    problems = list(errors(os.getenv('PR_BODY', ''), frontend_changed()))
    if problems:
        print('\n'.join(problems), file=sys.stderr)
        return 1
    print('PR body validation passed')
    return 0


if __name__ == '__main__':
    sys.exit(main())
