#!/usr/bin/env python3
"""Render two sampled terminal frames as a fixed-cell comparison HTML page.

Inputs are JSON objects containing a named frame: a list of rows of
[character, cell width, foreground palette index, background palette index, dim].
Usage: terminal-comparison.py BEFORE AFTER OUTPUT [--before-key initial] [--after-key applied]
"""
import argparse
import html
import json
import unicodedata
from pathlib import Path

BASE = ['#000000', '#cd0000', '#00cd00', '#cdcd00', '#0000ee', '#cd00cd', '#00cdcd', '#e5e5e5', '#7f7f7f', '#ff0000', '#00ff00', '#ffff00', '#5c5cff', '#ff00ff', '#00ffff', '#ffffff']


def palette(index):
    if type(index) is not int or not 0 <= index <= 255:
        raise ValueError('palette index must be an integer from 0 to 255')
    if index < 16:
        return BASE[index]
    if index < 232:
        scale = (0, 95, 135, 175, 215, 255)
        n = index - 16
        return '#%02x%02x%02x' % (scale[n // 36], scale[n // 6 % 6], scale[n % 6])
    v = 8 + (index - 232) * 10
    return '#%02x%02x%02x' % (v, v, v)


def dimensions(rows):
    if not isinstance(rows, list) or not rows:
        raise ValueError('frame must contain rows')
    widths = []
    for row in rows:
        if not isinstance(row, list) or not row:
            raise ValueError('each row must contain cells')
        width = 0
        for cell in row:
            if not isinstance(cell, list) or len(cell) != 5:
                raise ValueError('each cell must have character, width, foreground, background, dim')
            char, cells, fg, bg, dim = cell
            if not isinstance(char, str) or len(char) != 1 or char in '\r\n\t' or type(cells) is not int or cells not in (1, 2) or type(dim) is not bool:
                raise ValueError('invalid character, width or dim flag')
            if unicodedata.east_asian_width(char) in ('W', 'F') and cells != 2:
                raise ValueError('wide characters must occupy two cells')
            for color in (fg, bg):
                if color is not None:
                    palette(color)
            width += cells
        widths.append(width)
    if len(set(widths)) != 1:
        raise ValueError('rows must have equal cell widths')
    return widths[0], len(rows)


def board(rows):
    lines = []
    for y, row in enumerate(rows):
        spans = []
        x = 0
        for char, cells, fg, bg, dim in row:
            style = [f'width:calc(var(--cell) * {cells})']
            if fg is not None:
                style.append(f'color:{palette(fg)}')
            if bg is not None:
                style.append(f'background:{palette(bg)}')
            if dim:
                style.append('filter:brightness(.76)')
            spans.append(f'<span data-x="{x}" data-y="{y}" data-width="{cells}" style="{html.escape(";".join(style), quote=True)}">{html.escape(char)}</span>')
            x += cells
        lines.append('<div class="row">' + ''.join(spans) + '</div>')
    return '<div class="terminal">' + ''.join(lines) + '</div>'


def page(title, pairs):
    content = []
    for subtitle, before, after in pairs:
        if dimensions(before) != dimensions(after):
            raise ValueError('before and after frames must have identical dimensions')
        content.append(f'<h2>{html.escape(subtitle)}</h2><div class="comparison"><section><div class="label">지금</div>{board(before)}</section><section><div class="label">바꾼 뒤</div>{board(after)}</section></div>')
    return '''<!doctype html><html lang="ko"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>''' + html.escape(title) + '''</title><style>
:root{--cell:8px;color-scheme:dark}body{margin:24px;background:#171b22;font:16px system-ui;color:#e0e7ee}h1{font-size:24px}h2{font-size:18px;margin:28px 0 6px}.comparison{display:grid;grid-template-columns:max-content max-content;gap:16px;overflow-x:auto}.label{margin:3px 0 7px;color:#aab9c8}.terminal{background:#101216;color:#d8dee7;padding:8px;font:13px/17px "Noto Sans Mono CJK KR",monospace}.row{display:flex;height:17px}.row span{flex:none;overflow:hidden;white-space:pre;text-align:center}
</style><h1>''' + html.escape(title) + '</h1>' + '\n'.join(content) + '</html>\n'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('before', type=Path)
    parser.add_argument('after', type=Path)
    parser.add_argument('output', type=Path)
    parser.add_argument('--before-key', default='initial')
    parser.add_argument('--after-key', default='applied')
    parser.add_argument('--title', default='터미널 비교')
    args = parser.parse_args()
    a = json.loads(args.before.read_text(encoding='utf-8'))[args.before_key]
    b = json.loads(args.after.read_text(encoding='utf-8'))[args.after_key]
    args.output.write_text(page(args.title, [('', a, b)]), encoding='utf-8')


if __name__ == '__main__':
    main()
