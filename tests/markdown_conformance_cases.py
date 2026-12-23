from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ConformanceCase:
    name: str
    markdown: str
    fenced_line_spans: tuple[tuple[int, int], ...] = ()
    quoted_lines: tuple[int, ...] = ()
    heading_lines: tuple[int, ...] = ()


CASES: tuple[ConformanceCase, ...] = (
    ConformanceCase(
        name="basic_backtick_fence",
        markdown="prose before\n```\ncode line\n```\nprose after\n",
        fenced_line_spans=((1, 4),),
    ),
    ConformanceCase(
        name="basic_tilde_fence",
        markdown="prose before\n~~~\ncode line\n~~~\nprose after\n",
        fenced_line_spans=((1, 4),),
    ),
    ConformanceCase(
        name="fence_with_language_tag",
        markdown="```python\nx = 1\n```\n",
        fenced_line_spans=((0, 3),),
    ),
    ConformanceCase(
        name="fence_indented_3_spaces_still_valid",
        markdown="prose\n\n   ```\n   code\n   ```\nprose after\n",
        fenced_line_spans=((2, 5),),
    ),
    ConformanceCase(
        name="fence_indented_4_spaces_is_not_a_fence",
        markdown="prose\n\n    ```\n    code\n    ```\nprose after\n",
        fenced_line_spans=(),
    ),
    ConformanceCase(
        name="fence_backtick_in_info_string_is_not_a_fence",
        markdown="```code`sample\nprose, not code\n```\n",
        fenced_line_spans=((2, 3),),
    ),
    ConformanceCase(
        name="fence_after_unicode_line_separator_is_not_split",
        markdown="prose\u2028```example-secret\nAKIAZ7Q3XK2PLM4RT5WN\n```\n",
        fenced_line_spans=((2, 3),),
    ),
    ConformanceCase(
        name="fence_closer_must_be_at_least_as_long_as_opener",
        markdown="````json\ncontent with a decoy fence marker below\n```\nmore content after decoy\n````\n",
        fenced_line_spans=((0, 5),),
    ),
    ConformanceCase(
        name="fence_unclosed_runs_to_eof",
        markdown="prose\n```\nunterminated code\nmore code, never closed\n",
        fenced_line_spans=((1, 4),),
    ),
    ConformanceCase(
        name="fence_desync_regression_embedded_backtick_run",
        markdown='```json\n{"note": "see the ``` marker above", "id": 2}\n```\nprose after, not code\n',
        fenced_line_spans=((0, 3),),
    ),
    ConformanceCase(
        name="heading_basic_levels",
        markdown="# H1\n## H2\n### H3 with trailing ###\nprose\n",
        heading_lines=(0, 1, 2),
    ),
    ConformanceCase(
        name="heading_no_space_after_hash_is_not_a_heading",
        markdown="###notaheading\nprose\n",
        heading_lines=(),
    ),
    ConformanceCase(
        name="heading_inside_fenced_block_is_not_a_heading",
        markdown="```\n# not a real heading, this is code\n```\n# real heading\n",
        fenced_line_spans=((0, 3),),
        heading_lines=(3,),
    ),
    ConformanceCase(
        name="blockquote_basic",
        markdown="> quoted line one\n> quoted line two\nprose, not quoted\n",
        quoted_lines=(0, 1),
    ),
    ConformanceCase(
        name="blockquote_indented_4_spaces_is_not_recognized",
        markdown="prose\n\n    > looks like a quote but is 4-space indented\nprose after\n",
        quoted_lines=(),
    ),
    ConformanceCase(
        name="heading_single_leading_tab_is_indented_code_not_heading",
        markdown="prose\n\n\t# heading\nprose after\n",
        heading_lines=(),
    ),
    ConformanceCase(
        name="fence_single_leading_tab_is_indented_code_not_fence",
        markdown="prose\n\n\t```\n\tcode\n\t```\nprose after\n",
        fenced_line_spans=(),
    ),
    ConformanceCase(
        name="blockquote_space_then_tab_is_indented_code_not_quote",
        markdown="prose\n\n \t> quote?\nprose after\n",
        quoted_lines=(),
    ),
)


CASES_BY_NAME: dict[str, ConformanceCase] = {case.name: case for case in CASES}
