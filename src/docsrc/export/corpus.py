"""Original corpus filtering primitives, tweet cleanup and lexical export ranking."""
from __future__ import annotations

import datetime as dt
import re
import unicodedata
from pathlib import Path


def strip_markdown_frontmatter(text: str) -> str:
    """Return Markdown body text without leading YAML frontmatter."""
    if not text.startswith("---\n"):
        return text
    end = text.find("\n---", 4)
    if end < 0:
        return text
    return text[end + 4:].lstrip("\r\n")


QUOTE_PREFIX = re.compile(r"^ {0,3}>[ \t]?")
CALLOUT = re.compile(r"^\[!([\w-]+)\][+-]?\s*(.*)$")
FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
MEDIA_EXT = re.compile(r"\.(?:png|jpe?g|gif|webp|avif|heic|heif|bmp|svg|tiff?|mp4|mov|webm|m4v|mp3|m4a|wav|ogg|opus)$", re.I)


def dequote(line: str, limit: int | None = None) -> tuple[int, str]:
    depth = 0
    while limit is None or depth < limit:
        match = QUOTE_PREFIX.match(line)
        if not match:
            break
        depth += 1
        line = line[match.end():]
    return depth, line


def is_tweet_media(line: str) -> bool:
    # Standalone media embeds emitted by the plugin, including older files
    # without extensions. Preserve ordinary text hyperlinks and note embeds.
    match = re.fullmatch(r"!\[\[([^\]\n]+)\]\]", line)
    if match:
        path = match[1].split("|", 1)[0].strip()
        return (path.startswith(("reference/tweets/assets/", "reference/tweets/raw/"))
                or bool(MEDIA_EXT.search(path)))
    return bool(re.fullmatch(r"!\[(?:Embedded Media(?:\|\d+)?|Source image|Archived media)\]\([^\n]+\)", line, re.I))


def clean_tweet_body(body: str) -> str:
    parts: list[list[str]] = [[]]
    skip_depth: int | None = None
    fence: tuple[str, int, int] | None = None
    at_start = True
    for raw in body.splitlines():
        out = parts[-1]
        if fence is not None:
            char, width, outer_depth = fence
            _, line = dequote(raw, outer_depth)
            out.append(line)
            if re.fullmatch(r" {0,3}" + re.escape(char) + r"{" + str(width) + r",}[ \t]*", line):
                fence = None
            continue
        depth, line = dequote(raw)
        stripped = line.strip()
        callout = CALLOUT.fullmatch(stripped) if depth else None
        if skip_depth is not None:
            if depth >= skip_depth and not (callout and depth == skip_depth):
                continue
            skip_depth = None
        if callout:
            kind, label = callout[1].lower(), callout[2].strip()
            if ((kind == "info" and label.casefold() in ("attached media", "source screenshot"))
                    or (kind == "warning" and label.casefold() == "media archive incomplete")):
                skip_depth = depth
                if out and out[-1].strip():
                    out.append("")
                continue
            # Keep meaningful attribution and warnings, but not Obsidian syntax.
            if out and out[-1].strip():
                out.append("")
            out.append(f"**{label or kind.title()}**")
            at_start = False
            continue
        if depth == 0:
            if stripped == "## Live tweet capture":
                parts.append([])
                at_start = True
                continue
            if stripped in {"## Additional archived media", "## Screenshot evidence", "<!-- docsrc:screenshot-evidence -->"}:
                continue
            if at_start and line.startswith("# Tweet by "):
                at_start = False
                continue
            if re.fullmatch(r"\[View (?:original|source)\]\(https?://(?:[\w-]+\.)?(?:x|twitter)\.com/[^\s]+\)", stripped, re.I):
                continue
            if stripped.startswith("💬 ") and " | 🔁 " in stripped and " | ❤️ " in stripped:
                continue  # generated engagement metrics footer
        if is_tweet_media(stripped):
            continue
        if depth >= 2 and stripped.startswith("**Media:** "):
            continue  # generated description inside screenshot quoted tweet
        if re.fullmatch(r"\*\*Source:\*\* \[\[reference/tweets/raw/[^\n]+\]\]", stripped):
            continue
        opening = FENCE.fullmatch(line)
        if opening:
            marks = opening[1]
            fence = (marks[0], len(marks), depth)
        if not stripped and (not out or not out[-1].strip()):
            continue  # avoid leftover blank lines from removed blocks
        out.append(line)
        if stripped:
            at_start = False

    # A screenshot note may also contain a materialized live capture. Suppress
    # only identical cleaned text; retain differing captures with attribution.
    cleaned = []
    seen = set()
    for part in parts:
        text = "\n".join(part).strip()
        if not text or text in seen:
            continue
        seen.add(text)
        cleaned.append(text)
    return "\n\n**Live tweet capture**\n\n".join(cleaned) or "*(No textual content.)*"


SX_KINDS = ('tweet', 'website', 'document', 'book', 'clipping', 'image', 'transcript', 'publication', 'feed', 'bookmark', 'other')
SX_LABELS = {'tweet':'Tweets', 'website':'Websites', 'document':'Documents',
             'book':'Books', 'clipping':'Clippings', 'image':'Images', 'transcript':'Transcripts',
             'publication':'Publications', 'feed':'Feed items', 'bookmark':'Bookmarks', 'other':'Other sources'}


def sx_key(value):
    return str(value or '').strip().lstrip('@').casefold()


def sx_line(value):
    return ' '.join(str(value or '').split())


def sx_date(value):
    """Sortable source dates, no invented publication dates or timezone."""
    value=sx_line(value)
    if not value or value=='9999' or value.startswith('9999-'):
        return ''
    m=re.match(r'^(\d{4}-\d{2}-\d{2})(?:[T ](\d{2}:\d{2})(?::(\d{2}))?)?',value)
    if m:
        try:
            dt.date.fromisoformat(m[1])
            if m[2]: dt.time.fromisoformat(m[2]+':'+(m[3] or '00'))
            return m[1]+('T'+m[2]+':'+(m[3] or '00') if m[2] else '')
        except ValueError: return ''
    for fmt in ('%b %d, %Y','%B %d, %Y','%d %B %Y','%d %b %Y'):
        try: return dt.datetime.strptime(value,fmt).date().isoformat()
        except ValueError: pass
    return ''


def publication_stamp(value: str | None, date_key: str) -> tuple[str, str]:
    """Chronological key and display date, preserving recorded time precision."""
    if not date_key:
        return "9999", "Unknown date"
    text = sx_line(value)
    # The catalog key deliberately drops offsets and normalizes seconds.
    # Use the original publication metadata for display and absolute ordering
    # where a timezone was actually recorded. Never assume a missing zone.
    timestamp = None
    display = None
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?", text):
        try:
            timestamp = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
            display = text.replace("T", " ", 1)
        except ValueError:
            pass
    elif re.search(r"\b\d{2}:\d{2}\b", text):
        from email.utils import parsedate_to_datetime
        try:
            timestamp = parsedate_to_datetime(text)
            precision = "seconds" if re.search(r"\b\d{2}:\d{2}:\d{2}\b", text) else "minutes"
            display = timestamp.isoformat(sep=" ", timespec=precision)
        except (ValueError, TypeError, OverflowError):
            pass
    if timestamp is not None and display is not None:
        try:
            order = timestamp.astimezone(dt.timezone.utc).replace(tzinfo=None) if timestamp.utcoffset() is not None else timestamp
            return order.isoformat(), display
        except (ValueError, OverflowError):
            pass
    return date_key, date_key.replace("T", " ")


def sx_meta_authors(meta):
    # Explicit keys/names/author-note links, never fuzzy author matching.
    result=set()
    for field in ('author_key','author_screen_name','author','authors','author_entity'):
        value=meta.get(field)
        for item in (value if isinstance(value,list) else [value]):
            if not item: continue
            s=str(item).strip()
            if s.startswith('[[') and s.endswith(']]'):
                s=s[2:-2].split('|',1)[0].rsplit('/',1)[-1]
            result.add(sx_key(s))
    return result


def sx_tokens(text):
    # Conservative heuristic (NOT a model tokenizer). UTF-8 accounts for
    # non-ASCII scripts, punctuation/words for compact prose and markup.
    return max((len(text.encode('utf-8'))+2)//3,
               len(re.findall(r'\w+|[^\w\s]',text,flags=re.UNICODE)))


def sx_terms(text):
    from collections import Counter
    return Counter(re.findall(r'[^\W_]+',unicodedata.normalize('NFKC',text).casefold()))


def sx_passages(text, size=3200):
    """Nonoverlapping complete paragraphs where possible, bounded long ones."""
    current=''
    for paragraph in re.split(r'\n\s*\n',text):
        if not paragraph.strip(): continue
        if len(paragraph)>size:
            if current: yield current; current=''
            remaining=paragraph
            while len(remaining)>size:
                cut=remaining.rfind(' ',size//2,size+1)
                if cut<0: cut=size
                yield remaining[:cut].strip(); remaining=remaining[cut:].lstrip()
            current=remaining
        elif current and len(current)+2+len(paragraph)>size:
            yield current; current=paragraph
        else:
            current=(current+'\n\n'+paragraph).strip()
    if current: yield current


def sx_rank(rows,query,budget=None):
    """Local BM25 lexical passage ranking. No QMD/LLM invocation or embeddings."""
    import math
    from collections import Counter
    terms=set(sx_terms(query))
    if not terms: raise ValueError('Query must contain searchable terms')
    passages=[]; df=Counter(); total=0; n=0
    # Keep long-source excerpts small enough for tighter budgets.
    size=min(3200,max(240,(budget-120)*2)) if budget else 3200
    for e in rows:
        title=sx_terms(e['title'])
        for i,body in enumerate(sx_passages(e['body'],size),1):
            n+=1
            counts=sx_terms(body); length=sum(counts.values())
            hits={t:counts[t] for t in terms if counts[t]}
            df.update(hits.keys()); total+=length
            if hits or terms.intersection(title): passages.append((e,i,body,hits,length,title))
    # Include nonmatching passages in corpus length/DF statistics.
    average=total/max(n,1) or 1
    ranked=[]
    for e,i,body,hits,length,title in passages:
        score=sum(math.log(1+(n-df[t]+.5)/(df[t]+.5)) *
                  (f*2.2/(f+1.2*(.25+.75*length/average))) for t,f in hits.items())
        score+=.4*sum(1 for t in terms if title[t])
        ranked.append(dict(e,body=body,passage=i,score=score))
    return sorted(ranked,key=lambda e:(-e['score'],e['path'],e['passage']))


def sx_hybrid_rank(rows,query,budget=None):
    """Hybrid candidate passage ranking, separate from the original lexical algorithm."""
    hybrid=True
    import math
    from collections import Counter
    terms=set(sx_terms(query))
    if not terms: raise ValueError('Query must contain searchable terms')
    passages=[]; df=Counter(); total=0; n=0
    # Keep long-source excerpts small enough for tighter budgets.
    size=min(3200,max(240,(budget-120)*2)) if budget else 3200
    for e in rows:
        title=sx_terms(e['title'])
        ranges=e.get('section_ranges') if hybrid else None
        if ranges:
            chunks=((part,relevant) for start,end,relevant in ranges for part in sx_passages(e['body'][start:end],size))
        else:
            chunks=((part,False) for part in sx_passages(e['body'],size))
        for i,(body,relevant) in enumerate(chunks,1):
            n+=1
            counts=sx_terms(body); length=sum(counts.values())
            hits={t:counts[t] for t in terms if counts[t]}
            df.update(hits.keys()); total+=length
            semantic=hybrid and e.get('semantic_match')
            if hits or terms.intersection(title) or semantic:
                passages.append((e,i,body,hits,length,title,relevant))
    # Include nonmatching passages in corpus length/DF statistics.
    average=total/max(n,1) or 1
    ranked=[]
    for e,i,body,hits,length,title,relevant in passages:
        score=sum(math.log(1+(n-df[t]+.5)/(df[t]+.5)) *
                  (f*2.2/(f+1.2*(.25+.75*length/average))) for t,f in hits.items())
        score+=.4*sum(1 for t in terms if title[t])
        if hybrid:
            score+=float(bool(e.get('topic_match')))+.5*float(bool(e.get('summary_match')))+2*float(relevant)
        ranked.append(dict(e,body=body,passage=i,score=score))
    ranked.sort(key=lambda e:(-e['score'],e['path'],e['passage']))
    if hybrid:
        # Give each candidate source a chance before additional excerpts from
        # an already represented source consume the entire token budget.
        seen=set(); first=[]; rest=[]
        for e in ranked:
            (rest if e['path'] in seen else first).append(e)
            seen.add(e['path'])
        return first+rest
    return ranked


def sx_render_entry(e,args):
    title=e['title'] or Path(e['path']).stem
    if args.author:
        heading='## '+e.get('publication_display', e.get('display_date') or 'Unknown date')
        if e['kind']!='tweet': heading+=' — '+title
    elif args.timeline or args.query:
        heading=f"### {e['date'] or 'Unknown date'} — {e['kind'].title()}"
        if e['kind']!='tweet': heading+=' — '+title
    else: heading='### '+title
    lines=[heading]
    if not args.author and e['kind']!='tweet' and e['display_date']!='Unknown date':
        lines.append('**Date:** '+e['display_date'])
    if e['author'] and (not args.author or len(args.author)>1): lines.append('**Author:** '+e['author'])
    if not args.author and e.get('coverage'): lines.append('**Coverage:** '+e['coverage'])
    if not args.no_citations:
        if e['url']: lines.append('**Source:** '+e['url'])
        if not args.author or e.get('semantic_evidence'):
            if e['kind']!='tweet' or args.query or args.raw or e.get('version_id'): lines.append('**Note:** '+e['path'])
            if e.get('version_id'): lines.append('**Version:** '+e['version_id'])
    if 'passage' in e: lines.append(f"**Excerpt:** passage {e['passage']} (not the complete note)")
    return '\n\n'.join(lines)+'\n\n'+e['body'].strip()+'\n\n---\n\n'


def assemble_export(rows: list[dict], args, previous: dict[str, str], *, semantic_coverage=None,hybrid=False):
    current={e['path']:e['fingerprint'] for e in rows}
    removed=sorted(set(previous)-set(current))
    rows=[e for e in rows if previous.get(e['path'])!=e['fingerprint']]
    chronological=bool(args.author) or args.timeline
    if args.query: rows=(sx_hybrid_rank if hybrid else sx_rank)(rows,args.query,args.tokens)
    elif args.author: rows.sort(key=lambda e:(e.get('publication_order', e['date'] or '9999'),e['path']))
    elif chronological: rows.sort(key=lambda e:(e['date'] or '9999',e['path']))
    else: rows.sort(key=lambda e:(SX_KINDS.index(e['kind']),e['date'] or '9999',e['path']))
    title='# '+('Author corpus: '+', '.join(args.author) if args.author else 'Source corpus')
    if args.timeline: title+=' — timeline'
    if args.query: title+=' — relevant excerpts'
    header=title+'\n\n'
    if semantic_coverage is not None:
        header+=f"Semantic index: {semantic_coverage['indexed']}/{semantic_coverage['sources']} scoped sources indexed; {semantic_coverage['unindexed']} unindexed.\n\n"
        if semantic_coverage['searchable_summaries']!=semantic_coverage['indexed']:
            header+="Warning: some summary search entries are missing; reconcile the library.\n\n"
        if hybrid:
            header+="Retrieval combines topics, summary search and source text; excerpts are original source text.\n\n"
    if args.new_since: header+='Changes since checkpoint `'+args.new_since+'`.\n\n'
    if removed:
        header+='## Removed or no longer matching the selected scope\n\n'+'\n'.join('- '+p for p in removed)+'\n\n'
    if args.tokens and sx_tokens(header)>args.tokens:
        raise ValueError('Checkpoint removal list/header alone exceeds budget; increase --tokens')
    parts=[header]; used=sx_tokens(header); delivered={}; omitted=0; group=None
    for e in rows:
        section=''
        if not chronological and not args.query and group!=e['kind']: section='## '+SX_LABELS[e['kind']]+'\n\n'
        block=section+sx_render_entry(e,args)
        cost=sx_tokens(block)
        if args.tokens and used+cost>args.tokens:
            # Query mode already ranks bounded passages. For unranked
            # exports, omit oversize notes rather than mark partial as sent.
            omitted+=1; continue
        parts.append(block); used+=cost; group=e['kind']; delivered[e['path']]=e['fingerprint']
    if len(parts)==1 and not removed:
        msg='No matching new/changed content.' if args.new_since else 'No matching content fits the selection.'
        if args.tokens and used+sx_tokens(msg+'\n')>args.tokens: raise ValueError('No content fits the budget')
        parts.append(msg+'\n')
    result=''.join(parts).rstrip()+'\n'
    # Summed per-block estimates may differ slightly from whole-output count.
    if args.tokens and sx_tokens(result)>args.tokens: raise ValueError('Output exceeds estimated budget; increase --tokens')
    return result, current, delivered, omitted, removed, len(parts)-1
