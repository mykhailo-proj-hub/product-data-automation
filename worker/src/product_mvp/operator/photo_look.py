"""What a reviewer must answer about a photo offered by its place on the page (ADR 0069).

The place says whose photo it is; the look says whether anything visible contradicts it. Owner 27.12 «Погоджую, роби»:
a photo of the series suits its item when nothing visible contradicts, and a photo which cannot be told from a
similar item's stands with a mark, unless there is a doubt. With a doubt only a seen and fitting feature lets the
agent approve. Any contradiction goes to a person, and an agent never refuses such a photo by itself.
"""
VERSION = 'PHOTO_LOOK_V1'
PREFIX = 'PHOTO_PLACE_'
DOUBTS = {
    'NAMES_OTHER_CODE': 'файл названо іншим номером або моделлю, але виробник показує його тут',
    'NAMES_TWO_DIFFERENCES': 'у назві дві ознаки серії', 'ALSO_OTHER_PRODUCT': 'те саме фото стоїть карткою іншого товару',
    'SERIES_PHOTO': 'фото всієї серії, а не саме цього товару',
    'ONLY_IN_PAGE_DATA': 'сторінка називає це фото лише у своїх даних, але не показує',
}
ANSWERS = {
    'product': {'YES', 'NO', 'CANNOT_TELL'}, 'feature': {'MATCHES', 'NO_SIMILAR_ITEM', 'NOT_VISIBLE', 'CONTRADICTS'},
    'inscription': {'NONE', 'AGREES', 'CONTRADICTS'}, 'picture': {'PRODUCT', 'DETAIL', 'SCENE', 'DRAWING', 'ACCESSORY', 'OTHER'},
}
# The fifth question (owner 27.12 «всі фото з такими вадами мають передаватись в ші», ADR 0071). A flaw does not say
# that the photo is wrong: it says what an AI must correct on a copy before delivery, by rules/PHOTOS.md.
FLAW_ANSWERS = ('photoFlaws', 'checkerPhotoFlaws')
FLAWS = {
    'INSCRIPTION': 'напис на товарі, який треба прибрати', 'OUTSIDE_TEXT': 'напис або емблема поза товаром',
    'EXTRA_PART': 'деталь, якої немає в комплекті', 'SEVERAL_PRODUCTS': 'кілька різних товарів на одному фото',
    'WRONG_COLOUR': 'колір не цього товару', 'DRAWING': 'креслення без заливки',
    'BACKGROUND': 'тло не біле', 'OTHER': 'інша вада',
}
# Drawn on the picture itself, so they belong to every item which shares the picture.
PICTURE_FLAWS = {'INSCRIPTION', 'OUTSIDE_TEXT', 'DRAWING', 'BACKGROUND'}
MARK = 'Позначка: на вигляд не відрізнити від схожого товару; належність за місцем на сторінці виробника.'


def placed(reason):
    return str(reason or '').startswith(PREFIX)


def doubt(reason):
    """The operator's words for the doubt, or nothing."""
    return DOUBTS.get(str(reason or '').removeprefix(PREFIX), '') if placed(reason) else ''


def valid(look):
    return (isinstance(look, dict) and set(look) == {'version', *ANSWERS} and look['version'] == VERSION
            and all(isinstance(look[key], str) and look[key] in allowed for key, allowed in ANSWERS.items()))


def refusal(looks, reason, role):
    """Why these two answers do not let the agent approve, or None."""
    if len(looks) != 2 or not all(valid(look) for look in looks):
        return 'PHOTO_LOOK_REQUIRED'
    for look in looks:
        if look['feature'] == 'CONTRADICTS' or look['inscription'] == 'CONTRADICTS':
            return 'PHOTO_CONTRADICTS_ITEM'
        if look['product'] != 'YES':
            return 'PHOTO_PRODUCT_NOT_CONFIRMED'
        if look['picture'] != 'PRODUCT' and not (look['picture'] == 'DETAIL' and role == 'GALLERY_IMAGE'):
            return 'NOT_A_PRODUCT_PHOTO'
    return 'PHOTO_SIBLING_NOT_EXCLUDED' if doubt(reason) and any(look['feature'] != 'MATCHES' for look in looks) else None


def valid_flaws(flaws):
    """An empty list is an answer: looked, nothing to correct."""
    return (isinstance(flaws, list) and len(flaws) <= 20 and all(
        isinstance(flaw, dict) and set(flaw) == {'kind', 'text', 'place'} and isinstance(flaw['kind'], str)
        and flaw['kind'] in FLAWS and all(isinstance(flaw[key], str) and len(flaw[key]) <= 200 and flaw[key].isprintable()
                                          for key in ('text', 'place')) and flaw['place'].strip() for flaw in flaws))


def flaws_answered(item):
    return all(valid_flaws(item.get(key)) for key in FLAW_ANSWERS)


def flaws_text(flaws):
    """The operator's words for the flaws of one photo."""
    return '; '.join(FLAWS[flaw['kind']] + (f" «{flaw['text']}»" if flaw['text'] else '') + f" ({flaw['place']})" for flaw in flaws)


def looks_of(item):
    return [item.get('photoLook'), item.get('checkerPhotoLook')]


def marked(item):
    return any(isinstance(look, dict) and look.get('feature') == 'NOT_VISIBLE' for look in looks_of(item))
