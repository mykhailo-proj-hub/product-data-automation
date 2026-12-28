"""Whose photo is it? The place on the maker's page decides (ADR 0069).

Owner, 21.12: a photo on the page is the product, the maker has decided so. A file name neither proves nor
refuses: inside a series it shares the photos between the items, elsewhere it only raises a doubt which the
reviewer must answer. Every picture gets a place and a reason, so none of them disappears in silence.

Pure reading of one retained extraction. A photo is only a proposal; nothing here approves or fetches it.
"""
from __future__ import annotations

import re
from bisect import bisect_right
from pathlib import PurePosixPath
from urllib.parse import unquote, urljoin, urlsplit

VERSION = 'PHOTO_PLACE_V1'
METHOD = 'm02_photo_place_v1'
OWN, TEXT, OTHER_PRODUCT, CHROME = 'OWN', 'TEXT', 'OTHER_PRODUCT', 'CHROME'
TAKE, DOUBT, OTHER_ITEM, NOT_TAKEN = 'TAKE', 'DOUBT', 'OTHER_ITEM', 'NOT_TAKEN'

_RASTER = re.compile(r'\.(?:jpe?g|png|webp|gif|avif|bmp|tiff?)$', re.I)
# A picture size has a side of at least 100: tarp-12x24.jpg and tarp-12x36.jpg are two products.
_SIZE_NAME = re.compile(r'(?:[-_](?:\d{3,4}x\d{0,4}|\d{2}x\d{3,4})|-scaled|-e\d{12,14})$', re.I)
# p-80x80.jpg beside p.jpg is its thumbnail; tile-12x12.jpg may be a product.
_THUMB = re.compile(r'[-_]([4-9]\d)x\1$')
_SIZE_FOLDER = re.compile(r'(?:width|height|block|max|min|square|fit|fill|crop|scale)[-_]\d+(?:[-_x]\d+)?|\d+x\d+', re.I)
_WHOLE_FOLDER = re.compile(r'full|original', re.I)  # .../full/P.jpg and .../width-600/P.jpg are one picture.
_SIZE_QUERY = {'width', 'height', 'w', 'h', 'size', 'sizex', 'sizey', 'crop', 'format', 'fit', 'auto', 'dpr', 'q', 'quality', 'v', 'ver',
               't', 'ts', 'itok', 'file'}
# Blocks which show other products, whatever slider stands inside them, and headings above such blocks.
_OTHER_BLOCK = re.compile(
    r'related|similar|upsell|cross.?sell|you.?may|also.?(?:like|bought|view)|recommend|recently|featured.?product|accessor|(?<![a-z])spare', re.I)
# Lists of products; the page's own gallery may stand inside such a layout, so a gallery close to the picture is stronger.
_PRODUCT_LIST = re.compile(r'relat(?!ive)|recent|product.?card|product.?list|loop.?product|columns-\d|quick.?(?:add|buy|view)', re.I)
# Usually the site's own blocks.
_SITE_BLOCK = re.compile(r'promo|banner|newsletter|instagram|footer|header|navbar|main.?nav|menu|breadcrumb|cart.?drawer|search', re.I)
_OTHER_HEADING = re.compile(
    r'(?:related|similar|featured|recommended|accessor|you may|customers also|recently|more from|other products|spare|'
    r'complementary|frequently)', re.I)
_GALLERY = re.compile(
    r'gallery|carousel|swiper|slick|slider|splide|flexslider|product[-_ ]{0,2}(?:single)?[-_ ]{0,2}(?:media|image|photo|zoom|img|picture)|'
    r'(?:main|primary|item|detail)[-_ ]?(?:image|img|photo|media)|addtl-images|lightbox|fancybox|highslide|photoswipe|zoom[-_ ]?image', re.I)
# product_cat-accessories says what the product is, not what the block shows.
_TAXONOMY = re.compile(r'(?<!\S)(?:product_cat|product_tag|category|tag)-\S+', re.I)
# A maker may still put the product's photo into its banner or under such a heading: without another photo a person is asked.
_ASKED = {'SITE_BLOCK', 'OTHER_PRODUCTS_BLOCK'}
_SERVICE = {'logo', 'icon', 'sprite', 'spacer', 'placeholder', 'noimage', 'spinner', 'favicon'}
_PAGE_SERVICE = _SERVICE | {'badge', 'payment', 'visa', 'mastercard', 'paypal', 'amex', 'facebook', 'twitter', 'linkedin', 'youtube',
                            'instagram', 'pinterest', 'rss', 'captcha', 'gravatar', 'pixel', 'arrow', 'flag', 'loading', 'blank'}
_VIEW = {'front', 'rear', 'back', 'iso', 'isounder', 'under', 'side', 'top', 'left', 'right', 'web', 'inuse', 'open', 'box',
         'large', 'small'}
_CAMERA = re.compile(r'(?<![a-z0-9])(?:img|dsc|dscn|pic|image|screenshot|e)[-_ ]?\d[\d_-]*|\d{4}-\d\d-\d\d|\d+x\d+')
_CODE = re.compile(r'(?<![a-z0-9])[a-z]{2,6}[-_ ]?\d{2,5}[a-z]{0,3}(?![a-z0-9])')
_NOT_A_CODE = re.compile(
    r'(?:img|dsc|dscn|pic|picture|image|photo|web|px|page|slide|scr|screenshot|cam|mvi|p|pc|pcd|v|rev|no|nr|e|sb|large|small|size|'
    r'width|dimension|fig|view)[-_ ]?\d')


def _words(value):
    return re.findall(r'[a-z]+|\d+', value.casefold())


def _flat(value):
    return re.sub(r'[^a-z0-9]', '', value.casefold())


def says(text, value):
    """The value as whole words, however its parts are joined: T.E.A. Coated = T.E.A.-Coated."""
    parts = re.findall(r'[a-z0-9]+', value.casefold())
    return bool(parts) and re.search(
        r'(?<![a-z0-9])' + r'[\W_]*'.join(map(re.escape, parts)) + r'(?![a-z0-9])', text.casefold()) is not None


def picture_key(url):
    """One key for every size of one picture; the folder keeps two pictures with one file name apart."""
    parts = urlsplit(url)
    asked = re.search(r'(?:^|&)file=([^&]+)', parts.query)
    path = PurePosixPath('/' + unquote(asked[1] if asked else parts.path).lstrip('/'))
    stem = path.stem
    while (shorter := _SIZE_NAME.sub('', stem)) != stem and shorter:
        stem = shorter
    folders = [f for f in path.parent.parts if not _SIZE_FOLDER.fullmatch(f) and not _WHOLE_FOLDER.fullmatch(f)]
    # image.php?id=1 and ?id=2 are two pictures, ...jpg?width=200 and ?width=800 are one.
    named = '&'.join(sorted(p for p in parts.query.split('&') if p and p.partition('=')[0].casefold() not in _SIZE_QUERY))
    return ((parts.hostname or '').casefold(), '/'.join(folders).casefold(), (stem + path.suffix).casefold(), named)


def _smaller(url):
    """How much the address itself says that it is a smaller copy: nothing said comes first, then the widest."""
    parts = urlsplit(url)
    path = PurePosixPath(unquote(parts.path))
    folders = [f for f in path.parent.parts if _SIZE_FOLDER.fullmatch(f)]
    said = [*re.findall(r'(?:^|&)(?:width|w)=(\d{1,5})(?!\d)', parts.query), *re.findall(r'[-_](\d{2,4})x\d{0,4}$', path.stem),
            *(re.search(r'\d+', f)[0] for f in folders)]
    return bool(_SIZE_NAME.search(path.stem) or _THUMB.search(path.stem) or folders), -min(map(int, said), default=10 ** 6)


class _Page:
    """Lookups over one extraction, built once."""

    def __init__(self, extraction, page_url):
        self.nodes = {n['nodeId']: n for n in extraction['dom']['nodes']}
        self.url = page_url.split('#', 1)[0]
        self.base = page_url
        for node in self.nodes.values():
            if node['tag'] == 'base' and node['attributes'].get('href'):
                self.base = urljoin(page_url, node['attributes']['href'])
                break
        self.headings = sorted((n['locator']['start'], n['tag'], self.text(n)) for n in self.nodes.values()
                               if re.fullmatch('h[1-5]', n['tag']))
        self.headings = [h for h in self.headings if h[2]]
        self.starts = [h[0] for h in self.headings]
        title = min((n for n in self.nodes.values() if n['tag'] == 'h1' and self.text(n)), key=lambda n: (
            any(a['tag'] in {'header', 'footer', 'nav'} for a in self.above(n)), n['locator']['start']), default=None)
        self.title = title and title['locator']['start']
        self.around_title = {n['nodeId'] for n in self.above(title)} if title else set()
        self.titles = set(re.findall(r'\w{3,}', ' '.join(t for _, tag, t in self.headings if tag == 'h1').casefold()))

    def text(self, node, limit=200):
        pieces, pending = [], [node]
        while pending and limit:
            item = pending.pop()
            limit -= 1
            pieces.extend(item['directText'])
            pending.extend(self.nodes[i] for i in reversed(item['childNodeIds']))
        return ' '.join(' '.join(pieces).split())

    def above(self, node):
        """Ancestors, nearest first; classes of html and body describe the site, not a block."""
        result, node = [], self.nodes.get(node['parentNodeId'])
        while node is not None and node['tag'] not in {'html', 'body', '#document'}:
            result.append(node)
            node = self.nodes.get(node['parentNodeId'])
        return result

    def heading(self, node):
        """The nearest heading before this block. The page's own title may be Spare battery, and above it stands the menu."""
        at = bisect_right(self.starts, node['locator']['start']) - 1
        return self.headings[at][2] if at >= 0 and (self.title is None or self.starts[at] > self.title) else ''

    def after_title(self, node):
        at = bisect_right(self.starts, node['locator']['start'])
        return any(tag == 'h1' for _, tag, _ in self.headings[:at])

    def target(self, node, above):
        """Where a click on the picture leads: its own large file, this page, another page, or nowhere."""
        link = node if node['tag'] == 'a' else next((n for n in above if n['tag'] == 'a' and n['attributes'].get('href')), None)
        href = str(link['attributes'].get('href') or '').strip() if link else ''
        if not href:
            return None
        if href.startswith('#') or href.casefold().startswith('javascript:'):
            return 'SELF'
        try:
            address = urljoin(self.base, href)
            path = urlsplit(address)
        except ValueError:
            return 'ELSEWHERE'
        if _RASTER.search(unquote(path.path)):
            return 'PICTURE'
        def plain(url):
            return url.split('#', 1)[0].rstrip('/').casefold()
        return 'SELF' if plain(address) == plain(self.url) else 'ELSEWHERE'


def _context(node):
    return _TAXONOMY.sub(' ', ' '.join(str(node['attributes'].get(k) or '') for k in ('id', 'class')))


def _place(page, node, key, named, first):
    """(place, reason) of one occurrence of a picture."""
    above = page.above(node)
    # A header inside the article or the main part belongs to the product, not to the site.
    parts = next((i for i, n in enumerate(above) if n['tag'] in {'main', 'article', 'section'}), len(above))
    if any(n['tag'] == 'nav' for n in above) or any(n['tag'] in {'header', 'footer'} for n in above[parts:]) or (
            parts == len(above) and any(n['tag'] in {'header', 'footer'} for n in above)):
        return CHROME, 'PAGE_CHROME'
    words, target = set(_words(key[2])), page.target(node, above)
    if words & _SERVICE or key[2].endswith('.svg') or target != 'PICTURE' and set(_words(str(node['attributes'].get('alt') or ''))) & {'logo', 'icon'}:
        return CHROME, 'SERVICE_PICTURE'
    if target == 'ELSEWHERE':
        return OTHER_PRODUCT, 'LINKS_ELSEWHERE'
    gallery = any(_GALLERY.search(_context(n)) for n in above[:3])
    # A block which holds the page's own title is the product itself, whatever its classes say.
    beside = above[:next((i for i, n in enumerate(above) if n['nodeId'] in page.around_title), len(above))]
    # The heading above a whole slider speaks for it; inside a slider stand the names of single cards.
    block = next((n for n in reversed(beside[:9]) if _GALLERY.search(_context(n))), node)
    if (any(_OTHER_BLOCK.search(_context(n)) for n in beside[:9]) or _OTHER_HEADING.match(page.heading(block))
            or not gallery and any(_PRODUCT_LIST.search(_context(n)) for n in beside[:6])):
        return OTHER_PRODUCT, 'OTHER_PRODUCTS_BLOCK'
    if not gallery and any(n['tag'] in {'header', 'footer'} or _SITE_BLOCK.search(_context(n)) for n in above[:6]):
        return CHROME, 'SITE_BLOCK'
    if any(_GALLERY.search(_context(n)) for n in above[:9]):
        return OWN, 'GALLERY'
    if words & _PAGE_SERVICE:
        return CHROME, 'SERVICE_PICTURE'
    if key in named:
        return OWN, 'NAMED_BY_PAGE'
    if target == 'PICTURE' and node['tag'] != 'a':  # A bare text link to a file does not show the picture.
        return OWN, 'OPENS_LARGE_PICTURE'
    alt = set(re.findall(r'\w{3,}', str(node['attributes'].get('alt') or '').casefold()))
    if first and node['tag'] == 'img' and page.after_title(node) and len(alt & page.titles) >= 2:
        return OWN, 'FIRST_AFTER_TITLE'
    return TEXT, 'OUTSIDE_GALLERY'


def pictures(extraction, page_url):
    """Every picture of the page once, in page order: place, reason, its own words, and the links which show it."""
    from .jsonld_media import is_image
    page, result, first, read, cards, captions = _Page(extraction, page_url), {}, True, set(), set(), {}
    rank = {OWN: 0, TEXT: 1, OTHER_PRODUCT: 2, CHROME: 3}
    stated = {}
    for link in extraction['linkProposals']:
        if is_image(link) and link.get('resolvedUrl'):
            stated.setdefault(picture_key(link['resolvedUrl']), link)
    named = set(stated)
    metadata = {}
    for seen in extraction['observations']:
        if seen.get('rawLabel') == 'og:image' and isinstance(seen.get('rawValue'), str):
            try:
                url = urljoin(page.base, seen['rawValue'].strip())
                key = picture_key(url)
            except ValueError:
                continue
            named.add(key)
            metadata.setdefault(key, {**seen, 'resolvedUrl': url})
    for link in extraction['linkProposals']:
        url, node = link.get('resolvedUrl'), page.nodes.get(link.get('locator', {}).get('nodeId'))
        cover = link.get('locator', {}).get('attribute') == 'poster'
        if (link['kind'] != 'media_links' or is_image(link) or node is None
                or not str(url or '').casefold().startswith(('http://', 'https://'))  # data: pictures are part of the page.
                or not cover and node['tag'] not in {'img', 'source', 'a'}
                or node['tag'] == 'source' and not any(n['tag'] == 'picture' for n in page.above(node))
                or node['tag'] == 'a' and not _RASTER.search(unquote(urlsplit(url).path))):
            continue
        read.add(node['nodeId'])
        key = picture_key(url)
        place, reason = (CHROME, 'VIDEO_COVER') if cover else _place(page, node, key, named, first)
        first = first and place != OWN
        figure = next((n for n in page.above(node) if n['tag'] == 'figure'), None)
        if figure and figure['nodeId'] not in captions:
            captions[figure['nodeId']] = next((page.text(page.nodes[i]) for i in figure['childNodeIds']
                                               if page.nodes[i]['tag'] == 'figcaption'), '')
        caption = captions[figure['nodeId']] if figure else ''
        said = {PurePosixPath(key[2]).stem, caption, *(str(node['attributes'].get(k) or '') for k in ('alt', 'title'))} - {''}
        record = result.setdefault(key, {'key': key, 'place': place, 'reason': reason, 'said': set(), 'links': []})
        if rank[place] < rank[record['place']]:
            record.update(place=place, reason=reason)
        record['said'] |= said
        record['links'].append(link)
        if place == OTHER_PRODUCT:
            cards.add(key)
    for node in page.nodes.values():  # Only srcset or an unknown lazy attribute: seen, but the reader has no address for it.
        if node['tag'] == 'img' and node['nodeId'] not in read and not str(node['attributes'].get('src') or '').startswith('data:'):
            key = ('', '', f"picture {node['nodeId']}", '')
            place, _ = _place(page, node, key, named, False)
            result[key] = {'key': key, 'place': place, 'reason': 'ADDRESS_NOT_READ', 'said': set(), 'links': []}
    for key, link in {**metadata, **stated}.items():
        if key not in result:  # The page names it only in its data. A product's own structured picture is still its photo.
            service = bool(set(_words(key[2])) & _SERVICE) or not _RASTER.search(key[2])
            result[key] = {'key': key, 'said': {PurePosixPath(key[2]).stem}, 'links': [link],
                           **({'place': CHROME, 'reason': 'SERVICE_PICTURE'} if service else
                              {'place': OWN, 'reason': 'NAMED_BY_PAGE'} if key in stated else
                              {'place': OWN, 'reason': 'ONLY_IN_PAGE_DATA'})}
    files = {key[2:] for key in cards}  # The same file as a card of another product; its folder may differ.
    for key in list(result):
        path = PurePosixPath(key[2])
        whole = (*key[:2], _THUMB.sub('', path.stem) + path.suffix, key[3])
        if whole != key and whole in result:
            if key in cards:
                files.add(whole[2:])
            small, main = result.pop(key), result[whole]
            if rank[small['place']] < rank[main['place']]:
                main.update(place=small['place'], reason=small['reason'])
            main['said'] |= small['said']
            main['links'] += small['links']
    for picture in result.values():
        picture['card'] = picture['key'][2:] in files
    return [part for picture in result.values() for part in _by_shape(picture)]


def _by_shape(picture):
    """panel-600x400.jpg and panel-900x300.jpg without a panel.jpg are two pictures: copies of one keep its shape, only a small one is cut."""
    shapes, cut = [], []
    for link in picture['links']:
        size = re.search(r'[-_](\d+)x(\d+)$', PurePosixPath(unquote(urlsplit(link['resolvedUrl']).path)).stem)
        if size is None:
            return [picture]
        wide, high = max(int(size[1]), 1), max(int(size[2]), 1)
        same = next((links for shape, links in shapes if 0.95 < shape * high / wide < 1.05), None)
        if max(wide, high) <= 300:
            cut.append(link)
        elif same is None:
            shapes.append((wide / high, [link]))
        else:
            same.append(link)
    if len(shapes) < 2:
        return [picture]
    return [{**picture, 'apart': True, 'links': links + (cut if at == 0 else [])} for at, (_, links) in enumerate(shapes)]


def finder(shown):
    """address -> the picture of this page which it shows, in any of its sizes, or None."""
    exact = {link['resolvedUrl']: picture for picture in shown for link in picture['links']}
    whole = {picture['key']: picture for picture in shown if not picture.get('apart')}
    return lambda url: exact.get(url) or whole.get(picture_key(url))


def original(picture):
    """The links of the address worth taking: a picture's own large file before its smaller copies."""
    links = picture['links']
    url = min(links, key=lambda k: _smaller(k['resolvedUrl']))['resolvedUrl']
    return [k for k in links if k['resolvedUrl'] == url]


def _other_code(part, stem):
    """The file carries a number of the same kind as the item's, but another one: 101317 for 101195, EN104-SB for EN104-SC."""
    low = stem.casefold()
    if part.isdigit():
        if len(part) < 4 or says(low, part):
            return None
        return next((m[1] for m in re.finditer(r'(?<![a-z0-9])(\d{5,7})(?![a-z0-9])', _CAMERA.sub('', low))
                     if abs(len(m[1]) - len(part)) <= 1), None)
    tokens = _words(part)
    at = next((i for i, t in enumerate(tokens) if t.isdigit()), 0)
    if not at:  # 210-204 for 210-203: written the same way, digits and letters in the same places.
        shape = ''.join(r'\d{%d}' % len(t) if t.isdigit() else '[a-z]{1,4}' if t.isalpha() else '[-_. ]?'
                        for t in re.findall(r'\d+|[a-z]+|[^a-z0-9]+', part.casefold()))
        found = [m[0] for m in re.finditer(r'(?<![a-z0-9])' + shape + r'(?![a-z0-9])', _CAMERA.sub('', low))]
        return next((m for m in found if _flat(m) != _flat(part)), None) if len(_flat(part)) > 4 and not says(low, part) else None
    root, mine = tokens[:at + 1], ''.join(tokens[at + 1:])
    found = re.search(r'(?<![a-z0-9])' + r'[-_. ]?'.join(map(re.escape, root)) + r'(?!\d)(.*)', low)
    rest = ''
    for token in _words(found[1]) if found else ():
        if token in _VIEW or token.isdigit() and len(token) >= 3 or token.isalpha() and len(token) > 4:
            break
        rest += token
    return ''.join(root) + rest if rest and rest != mine else None


def share(shown, part, *, series=False, bound=None, numbers=(), difference=None, letters=None, title='', slug=''):
    """What each picture is for one item: (picture, verdict, reason, detail), the strongest first.

    bound: the maker's own data, picture key -> numbers. numbers: every item number of the page. difference and
    letters: what separates the items of the series (ADR 0067). Nothing is left out of the answer.
    """
    bound = bound or {}
    others = [n for n in dict.fromkeys([*numbers, *(n for values in bound.values() for n in values)]) if _flat(n) != _flat(part)]
    sizes = {value for _, value in (difference or {}).get('cells', ())} if (difference or {}).get('sized') else set()
    values = [v for v in (difference or {}).get('series', ()) if v not in sizes and re.search(r'[a-z]{2}', v.casefold())]
    mine = set((difference or {}).get('values', ()))
    known = _flat(' '.join([part, *others, title, slug]))
    result = []
    for picture in shown:
        stem = PurePosixPath(picture['key'][2]).stem
        # Outside a gallery only the maker's own words tie a picture to the item: its data or the exact number in the name.
        if (picture['place'] not in {OWN, TEXT} or not picture['links'] or picture['place'] == TEXT
                and picture['key'] not in bound and not (says(stem, part) and not _other_code(part, stem))):
            result.append((picture, NOT_TAKEN, picture['reason'], ''))
            continue
        said = ' '.join(sorted(picture['said']))
        owners = sorted(bound.get(picture['key'], ()))
        names = [n for n in [part, *others] if says(said, n)]
        tail = re.sub(r'^[\W_]+', '', stem[len(slug):]).upper() if slug and stem.startswith(slug.casefold()) else ''
        seen = [v for v in values if says(said, v)]
        if tail in (letters or {}) and letters[tail] not in seen:
            seen.append(letters[tail])
        near = _other_code(part, stem)
        foreign = [m[0] for m in _CODE.finditer(stem.replace('_', ' '))
                   if _flat(m[0]) not in known and not _NOT_A_CODE.match(m[0])
                   and not any(_flat(m[0]).startswith(_flat(n)) or _flat(n).startswith(_flat(m[0])) for n in (slug, part) if len(_flat(n)) > 3)]
        if any(_flat(o) == _flat(part) for o in owners):
            verdict = TAKE, 'BOUND_TO_ITEM', ''
        elif owners and series:
            verdict = OTHER_ITEM, 'BOUND_TO_OTHER', owners[0]
        elif part in names and not near:
            verdict = TAKE, 'NAMES_ITEM', ''
        elif names and part not in names and series:
            verdict = OTHER_ITEM, 'NAMES_OTHER_ITEM', names[0]
        elif seen and series:
            verdict = ((DOUBT, 'NAMES_TWO_DIFFERENCES', ', '.join(seen)) if len(seen) > 1 else
                       (TAKE, 'NAMES_DIFFERENCE', seen[0]) if seen[0] in mine else (OTHER_ITEM, 'NAMES_OTHER_DIFFERENCE', seen[0]))
        elif owners or near or foreign or names:  # The shop's own number for this product may differ from the Part #.
            verdict = DOUBT, 'NAMES_OTHER_CODE', (near or [*owners, *foreign, *names][0]).upper()
        elif picture['card']:
            verdict = DOUBT, 'ALSO_OTHER_PRODUCT', ''
        elif picture['reason'] == 'ONLY_IN_PAGE_DATA':
            verdict = DOUBT, 'ONLY_IN_PAGE_DATA', ''
        elif series:
            verdict = DOUBT, 'SERIES_PHOTO', ''
        else:
            verdict = TAKE, 'ITEM_PAGE', ''
        result.append((picture, *verdict))
    if any(verdict in {TAKE, DOUBT} and reason != 'ONLY_IN_PAGE_DATA' for _, verdict, reason, _ in result):
        # The page shows a photo of its own; a picture for social networks is only listed.
        result = [(p, NOT_TAKEN, reason, '') if reason == 'ONLY_IN_PAGE_DATA' else (p, v, reason, detail) for p, v, reason, detail in result]
    level = {'BOUND_TO_ITEM': 0, 'NAMES_ITEM': 1, 'NAMES_DIFFERENCE': 2}
    return sorted(result, key=lambda r: (r[1] not in {TAKE, DOUBT}, level.get(r[2], 3)))


def _known(extraction, page_url, part):
    """Everything the program itself knows about the item and its neighbours on this page: the arguments of share()."""
    from .html_dom_queries import _identity, _products
    from .jsonld_media import image_records
    from .selected_item import selected_item_proof
    from .series_row import note_letters, series_row_proof
    indexed = extraction if '_bridge_nodes' in extraction else dict(
        extraction, _bridge_nodes={n['nodeId']: n for n in extraction['dom']['nodes']}, _bridge_source_text=None)
    matches, product_ids, mixed = _identity(indexed, part)
    numbers, difference, letters, series = (), None, None, mixed
    if not (matches or product_ids or mixed):
        row = selected_item_proof(extraction, page_url, part)
        if row is None:
            row = series_row_proof(extraction, page_url, part)
            if row is not None:
                numbers, difference = row['numbers'], row['difference']
                letters = note_letters(difference['note']['text']) if difference and difference['note'] else None
        series = row is not None
    if mixed:
        products = _products(indexed)
        numbers = sorted({o['rawValue'] for o in extraction['observations'] if o.get('structuredObjectId') in products
                          and o.get('rawLabel') in ('sku', 'mpn', 'model') and isinstance(o.get('rawValue'), str)})
    bound = {}
    for image in image_records(extraction)[0]:
        if image.get('resolvedUrl'):
            bound.setdefault(picture_key(image['resolvedUrl']), set()).add(image['locator']['ownerSku'])
    page = _Page(extraction, page_url)
    title = ' '.join(text for _, tag, text in page.headings if tag == 'h1')
    slug = unquote(urlsplit(page_url).path).rstrip('/').rsplit('/', 1)[-1].casefold()
    return dict(series=series, bound=bound, numbers=numbers, difference=difference, letters=letters, title=title, slug=slug)


def item_photos(extraction, page_url, part, *, shown=None):
    """share() for one item of a page. shown: pictures() of this page."""
    return share(pictures(extraction, page_url) if shown is None else shown, part, **_known(extraction, page_url, part))


def taken(shared):
    return [(picture, reason) for picture, verdict, reason, _ in shared if verdict in {TAKE, DOUBT}]


def _got(shared, urls):
    """The pictures which these addresses show; an address the program cannot use gives the item nothing."""
    find = finder([picture for picture, *_ in shared])
    found = {id(find(url)) for url in urls}
    return [(p, reason) for p, _, reason, _ in shared if id(p) in found]


def unexplained(shared, given=None):
    """Photo fields which may not stay empty by themselves: the page shows photos and the item has none, or no gallery at all.

    given: the pictures which the item really got, by this rule or by the older one, see _got().
    """
    given = taken(shared) if given is None else given
    body = [p for p, verdict, _, _ in shared if p['place'] == TEXT and verdict == NOT_TAKEN]
    if not given and (body or any(p['place'] == OWN or p['reason'] in _ASKED for p, *_ in shared)):
        return ['Image', 'Images']
    return ['Images'] if body and all(p['reason'] == 'FIRST_AFTER_TITLE' for p, _ in given) else []


def mark_item_photos(links, extraction, page_url, parts):
    """Under a small limit the item's own photos are asked for before menu pictures. Order only, per accepted row."""
    from .discovery_input import overlay_link
    wanted, shown = {}, pictures(extraction, page_url)
    for row_id, part in parts.items():
        for picture, _ in taken(item_photos(extraction, page_url, part, shown=shown)):
            wanted.setdefault(original(picture)[0]['resolvedUrl'], []).append(row_id)
    return [overlay_link(link, {'namedAsPageRows': sorted({*link.get('namedAsPageRows', ()), *wanted[link['resolvedUrl']]})})
            if link.get('kind') == 'media_links' and link.get('resolvedUrl') in wanted else link for link in links]


def page_files(extraction, page_url, part, offered, *, shown=None, service=()):
    """What the page shows and the item did not get: file names and reason codes, for the cabinet and the reviewer.

    offered: addresses of the photos and documents the item did get. service: addresses refused for a name like logo.
    Menu pictures and other products are only counted.
    """
    page, known = _Page(extraction, page_url), _known(extraction, page_url, part)
    shared = share(pictures(extraction, page_url) if shown is None else shown, part, **known)
    left, counts, given = [], {}, _got(shared, offered)
    got, refused = {id(p) for p, _ in given}, {id(p) for p, _ in _got(shared, service)}
    for picture, verdict, reason, detail in shared:
        if id(picture) in got:
            continue
        if verdict in {TAKE, DOUBT}:
            here = picture['key'][0] == (urlsplit(page_url).hostname or '').casefold()
            left.append({'kind': 'IMAGE', 'file': picture['key'][2][:160], 'reason': 'OTHER_SITE' if not here else
                         'SERVICE_NAME' if id(picture) in refused else 'ADDRESS_NOT_READ'})
            continue
        if picture['place'] in {CHROME, OTHER_PRODUCT} and verdict == NOT_TAKEN and (given or reason not in _ASKED):
            counts[reason] = counts.get(reason, 0) + 1
        else:
            left.append({'kind': 'IMAGE', 'file': picture['key'][2][:160], 'reason': reason, **({'detail': detail[:80]} if detail else {})})
    seen = set()
    for link in extraction['linkProposals']:
        url, node = str(link.get('resolvedUrl') or ''), page.nodes.get(link.get('locator', {}).get('nodeId'))
        path = unquote(urlsplit(url).path) if url.startswith(('http://', 'https://')) else ''
        if (link['kind'] != 'document_links' or not path.casefold().endswith('.pdf') or url in offered or url in seen
                or node is None or any(n['tag'] in {'header', 'footer', 'nav'} for n in page.above(node))):
            continue
        seen.add(url)
        left.append({'kind': 'DOCUMENT', 'file': path.rsplit('/', 1)[-1][:160], 'reason': 'OTHER_DOCUMENT'})
    documents = any(unquote(urlsplit(u).path).casefold().endswith('.pdf') for u in offered)
    missing = unexplained(shared, given) + (['Datasheets'] if seen and not documents else [])
    return {'policyVersion': VERSION, 'photosShown': sum(p['place'] in {OWN, TEXT} for p, *_ in shared),
            'photosTaken': len(given),
            'notTaken': [f for kind in ('IMAGE', 'DOCUMENT') for f in [x for x in left if x['kind'] == kind][:40]],
            'notTakenCount': {kind: sum(f['kind'] == kind for f in left) for kind in ('IMAGE', 'DOCUMENT')},
            'otherPictures': dict(sorted(counts.items())), 'unexplained': missing,
            # What a photo of the series may show instead of this item.
            **({'series': {'numbers': [n[:80] for n in known['numbers'][:40]],
                           'differences': [v[:80] for v in (known['difference'] or {}).get('series', ())[:40]]}} if known['series'] else {})}
