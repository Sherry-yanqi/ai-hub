import ast
import os
import re
import subprocess
import sys
import tokenize
from pathlib import Path


TEXT_JOIN = re.compile(
    r'''["']/home/?["']\s*\)*\s*(?:[+/]|\$|["'])'''
    r'''|["'][a-z]{2,}["']\s*\+\s*["'][a-z]{2,}["']'''
)


def is_fragment(node):
    return (isinstance(node, ast.Constant) and isinstance(node.value, str)
            and re.fullmatch('[a-z]{2,}', node.value))


def suspicious_lines(source, suffix):
    if suffix != '.py':
        return {source.count('\n', 0, match.start()) + 1
                for match in TEXT_JOIN.finditer(source)}

    lines = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.JoinedStr) and any(
            isinstance(part, ast.Constant) and part.value in ('/home', '/home/')
            for part in node.values
        ):
            lines.add(node.lineno)
        if not isinstance(node, ast.BinOp) or not isinstance(node.op, (ast.Add, ast.Div)):
            continue
        left = node.left
        if isinstance(left, ast.Call) and left.args:
            left = left.args[0]
        if isinstance(left, ast.Constant) and left.value in ('/home', '/home/'):
            lines.add(node.lineno)
        elif isinstance(node.op, ast.Add) and is_fragment(node.left) and is_fragment(node.right):
            lines.add(node.lineno)
    return lines


def main():
    files = subprocess.check_output(['git', 'ls-files', '-z', '--cached', '--others', '--exclude-standard'])
    failed = False
    for name in files.split(b'\0'):
        path = Path(os.fsdecode(name))
        if path.is_symlink() or not path.is_file():
            continue
        try:
            if path.suffix == '.py':
                with tokenize.open(path) as stream:
                    source = stream.read()
            else:
                data = path.read_bytes()
                if b'\0' in data:
                    continue
                source = data.decode(errors='replace')
            lines = suspicious_lines(source, path.suffix)
        except (SyntaxError, UnicodeError) as error:
            print(f'{path}:{getattr(error, "lineno", None)}: cannot parse source', file=sys.stderr)
            failed = True
            continue
        for line in sorted(lines):
            print(f'{path}:{line}: possible split username or host path', file=sys.stderr)
            failed = True
    if not failed:
        print('split host path scan passed')
    return int(failed)


if __name__ == '__main__':
    sys.exit(main())
