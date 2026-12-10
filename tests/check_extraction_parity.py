"""Verify actual pre-extraction routines, not the legacy facade that imports them.

Run from the repository root. The CI job fetches the one pinned original
commit. This is a test-only source comparison, never a production dependency.
"""
from __future__ import annotations

import ast
from pathlib import Path
import subprocess
import tempfile

BASELINE = "a2d349f3b108ebef7d8ef288346df3901fe66913"
ROOT = Path(__file__).resolve().parents[1]
EXACT = {
    "acquisition/book_structure.py": """
        decode_mutool_outline_title mutool_outline_page parse_mutool_outline_output read_pdf_outline
        choose_pdf_outline_entries ebook_cleanup_filter_text postprocess_ebook_markdown write_ebook_cleanup_filter
        xml_local_name xml_attr_local direct_xml_children normalize_epub_internal_path epub_toc_entries
        epub_html_targets parse_verse_anchor_id verse_anchor_occurrences bible_anchor_profile inject_chapter_markers
        split_markdown_by_tokens pandoc_epub_xhtml_text extract_bible_anchor_sections extract_toc_target_sections
        markdown_heading_title normalized_section_title section_number toc_heading_score markdown_heading_records
        match_toc_to_markdown toc_display_title split_ebook_markdown derive_epub_structure_plan book_nav_label
        safe_book_nav_heading prepare_book_navigation annotate_ebook_navigation render_book_structure_contents ebook_to_epub
    """,
    "acquisition/pdf_text.py": """
        pdf_is_table_like pdf_dehyphenate_pair pdf_line_ends_sentence pdf_join_prose_lines pdf_reflow_block
        reflow_pdf_page pdf_asset_embed
    """,
    "acquisition/pdf_native.py": "parse_pdf_text parse_pdfimages_list",
    "acquisition/tweet_identity.py": """
        normalize_twitter_author_key twitter_key_from_url canonical_tweet_identity norm_handle handle_plain norm_text
        norm_ts tweet_fingerprint screenshot_match_keys tweet_duplicate_text tweet_match_score unique_tweet_match
        live_status_id live_node_id live_date_fields tweet_note_url tweet_note_status_id tweet_note_match_timestamp
    """,
    "acquisition/tweet_fetch.py": "live_check_http_url live_media_extension",
    "acquisition/vtt.py": "clean_vtt clean_vtt_text vtt_time_seconds clean_vtt_cue_text parse_webvtt subtitle_overlap_trim webvtt_to_prose",
    "acquisition/screenshot.py": """
        compact_context_tweet _tweet_has_absolute_visible_date normalize_conversation_structure
        mixed_vision_prompt _normalize_mixed_vision_result tweet_vision_prompt quote_lines
    """,
    "acquisition/vision.py": """
        progress_log VisionJSONError VisionRequestError provider_error_info retry_after_from_http_error
        extract_message_text isolate_json_object decode_model_json
    """,
    "acquisition/native_io.py": "sha256_file vault_rel",
    "acquisition/attribution.py": "first_meta_string extract_first_handle deterministic_web_author deterministic_document_author",
    "export/corpus.py": """
        strip_markdown_frontmatter dequote sx_key sx_line sx_date sx_meta_authors
        sx_tokens sx_terms sx_passages sx_rank
    """,
    "core/metadata.py": """
        normalize_user_tag tags_from_meta_value parse_cli_tags normalize_path_tag_component
        explicit_import_roots source_relpath_for_import
    """,
}


def original(path: str) -> ast.Module:
    return ast.parse(subprocess.check_output(
        ["git", "show", f"{BASELINE}:{path}"], cwd=ROOT, text=True), filename=path)


def definitions(module: ast.Module) -> dict:
    # Python's last definition wins (the original has one repeated helper).
    return {node.name: node for node in module.body
            if isinstance(node,(ast.FunctionDef,ast.AsyncFunctionDef,ast.ClassDef))}


def isolated(old: dict, names: list[str], current_module, **overrides):
    """Run only the selected original pure routines with their dependencies.

    No original top-level CLI/configuration, database, model or network
    execution. Use synthetic fixture arguments and current shared helpers.
    """
    scope = dict(vars(current_module), **overrides)
    tree = ast.Module(body=[old[name] for name in names],type_ignores=[])
    exec(compile(tree,"<original extraction fixtures>","exec"),scope)
    return scope


def require_equal(name, observed, expected):
    if observed != expected:
        raise AssertionError(f"extraction parity failed: {name}")


def main():
    old=definitions(original("tools/_docsrc.py"))
    checked=0
    mismatches=[]
    for file,names in EXACT.items():
        current=definitions(ast.parse((ROOT/"src/docsrc"/file).read_text()))
        for name in names.split():
            if name not in old or name not in current:
                mismatches.append(f"{file}:{name} missing")
            elif ast.dump(old[name])!=ast.dump(current[name]):
                mismatches.append(f"{file}:{name} changed")
            checked+=1
    if mismatches:
        raise AssertionError("Pure extraction definitions drifted:\n"+"\n".join(mismatches))
    print(f"{checked} original definitions are AST-identical to {BASELINE}")

    # Changed signatures/boundary hooks must preserve the original valid-input
    # behavior. Compare independent original function objects, not wrappers
    # that import the current implementation.
    from docsrc.acquisition import pdf_text, book_structure, media_native, html_text, attribution
    from docsrc.core import metadata
    from docsrc.export import corpus
    pages=["A paragraph ends here.\nThe next line starts.\n\nYear    Value\n2024    12.5", "Second page.\nEnd of text."]
    old_pdf=isolated(old,["render_pdf_pages"],pdf_text)
    for preserve in (False,True):
        for markers in (False,True):
            for assets in ({},{1:["figure.png"]}):
                options=dict(preserve_layout=preserve,page_markers=markers,assets_by_page=assets)
                require_equal("PDF renderer",pdf_text.render_pdf_pages(pages,**options),
                              old_pdf["render_pdf_pages"](pages,**options))
    old_book=isolated(old,["render_pdf_book_body"],book_structure)
    require_equal("PDF book renderer",book_structure.render_pdf_book_body(pages),
                  old_book["render_pdf_book_body"](pages))
    old_media=isolated(old,["choose_caption"],media_native)
    for data in ({"subtitles":{"en-GB":[]},"automatic_captions":{"en":[]}},
                 {"subtitles":{"de":[]},"automatic_captions":{"en-orig":[]}},
                 {"subtitles":{"fr":[]}},{}):
        require_equal("caption selection",media_native.choose_caption(data),
                      old_media["choose_caption"](data))
    old_html=isolated(definitions(original("tools/_source_web.py")),["PageText","extract"],html_text)
    for raw in (b"<html><head><title>A</title></head><body><nav>Menu</nav><article>A paragraph.</article></body></html>",
                b"<p>Hello <span>world</span></p><script>ignore</script><div aria-hidden='true'>hidden</div><p>End.</p>"):
        require_equal("HTML visible text",html_text.extract(raw),old_html["extract"](raw))
    trie,depth,_=metadata.build_path_tag_trie(["history/ww1","research"])
    old_tags=isolated(old,["tags_from_relpath"],metadata,_PATH_TAG_TRIE=trie,_PATH_TAG_MAX_DEPTH=depth)
    for value in (Path("History/WW1/Other/file.pdf"),Path("Research/file.txt"),None):
        require_equal("path tag trie",metadata.tags_from_relpath(value,trie,depth,known_only=False),
                      old_tags["tags_from_relpath"](value))
    # The fresh default only emits configured vocabulary, an explicit privacy
    # decision in the new design, not an unnoticed extraction change.
    old_frontmatter=isolated(old,["parse_frontmatter_rich"],attribution)
    text="---\ntitle: Example\nauthor: Alice\ntags:\n  - history/ww1\n  - research\n---\n\nBody."
    with tempfile.TemporaryDirectory() as folder:
        file=Path(folder)/"note.md"
        file.write_text(text)
        require_equal("frontmatter parser",attribution.parse_frontmatter_text(text),
                      old_frontmatter["parse_frontmatter_rich"](file))
    old_clean=isolated(old,["clean_tweet_body"],corpus)
    raw="> [!quote] Quoting @a\n> A test.\n\n![[reference/tweets/assets/figure.png]]\n\n[View source](https://x.com/a/status/1)"
    require_equal("tweet corpus cleaner",corpus.clean_tweet_body(raw),old_clean["clean_tweet_body"](raw))
    print("Original boundary behavior fixtures passed (PDF, caption, HTML, tags, frontmatter, corpus).")


if __name__=="__main__":
    main()
