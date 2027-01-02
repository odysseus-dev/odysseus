"""Normalize the small theme palette without discarding explicit choices."""
import math
import re

THEME_PRESETS = ('dark', 'light', 'midnight', 'cyberpunk', 'retrowave', 'forest',
                 'ocean', 'ume', 'terminal', 'organs', 'gpt', 'claude', 'cute',
                 'eclipse', 'porcelain', 'arcade', 'blueprint', 'monolith', 'yoyo')

BACKGROUND_PATTERNS = ('none', 'dots', 'synapse', 'rain', 'constellations',
                       'perlin-flow', 'petals', 'sparkles', 'embers',
                       'starfield-depth', 'ascii-fireflies')

THEME_DENSITIES = ('comfortable', 'compact', 'spacious')
THEME_FONT_RE = re.compile(r'^[A-Za-z0-9 _.-]{1,64}$')
THEME_EFFECT_BOUNDS = {
    'bgEffectIntensity': (0.0, 1.0),
    'bgEffectSize': (0.2, 3.0),
    'bgEffectSpeed': (0.05, 2.5),
}

CUSTOM_THEME_NAME_MAX_LEN = 64
CUSTOM_THEME_NAME_RE = re.compile(r'^[a-z0-9][a-z0-9_-]{0,63}$')
RESERVED_CUSTOM_THEME_NAMES = frozenset({
    '__proto__', 'constructor', 'prototype', 'tostring', 'valueof', 'hasownproperty',
})
HEX_COLOR_RE = re.compile(r'^#[0-9a-fA-F]{6}$')
MAX_CUSTOM_THEMES = 8

_CUSTOM_THEME_BASE_COLOR_KEYS = frozenset({'bg', 'fg', 'panel', 'border', 'red'})
_CUSTOM_THEME_NUMERIC_KEYS = frozenset(THEME_EFFECT_BOUNDS.keys())
_CUSTOM_THEME_STYLE_KEYS = (
    _CUSTOM_THEME_NUMERIC_KEYS
    | frozenset({'font', 'density', 'bgPattern', 'bgEffectColor', 'frosted'})
)
_CUSTOM_THEME_ALLOWED_KEYS = _CUSTOM_THEME_BASE_COLOR_KEYS | _CUSTOM_THEME_STYLE_KEYS | frozenset({'advanced'})
_ACTIVE_THEME_ALLOWED_KEYS = frozenset({'name', 'colors'}) | _CUSTOM_THEME_STYLE_KEYS
_ADVANCED_KEY_RE = re.compile(r'^[A-Za-z][A-Za-z0-9_-]{0,63}$')


def _validate_custom_theme_slug(slug, *, raw_label=None):
    shown = slug if raw_label is None else raw_label
    if (
        not isinstance(slug, str)
        or not slug
        or len(slug) > CUSTOM_THEME_NAME_MAX_LEN
        or CUSTOM_THEME_NAME_RE.fullmatch(slug) is None
        or slug in RESERVED_CUSTOM_THEME_NAMES
    ):
        raise ValueError(
            f'Invalid theme name {shown!r}. Use ASCII letters, digits, hyphens, '
            f'underscores, or spaces (converted to hyphens, 1-{CUSTOM_THEME_NAME_MAX_LEN} chars, '
            'starting with a letter or digit).'
        )
    return slug


def normalize_custom_theme_name(raw_name):
    """Normalize and strictly validate a custom theme slug."""
    if not isinstance(raw_name, str):
        raise ValueError('Theme name must be a non-empty string.')
    slug = re.sub(r'\s+', '-', raw_name.strip().lower())
    return _validate_custom_theme_slug(slug, raw_label=raw_name)


def _validate_color_dict(label, colors):
    if not isinstance(colors, dict):
        raise ValueError(f'{label} colors must be a JSON object.')
    unknown = set(colors.keys()) - (_CUSTOM_THEME_BASE_COLOR_KEYS | {'advanced'})
    if unknown:
        raise ValueError(f'{label} has unsupported color keys: {", ".join(sorted(map(str, unknown)))}.')
    for color_key in _CUSTOM_THEME_BASE_COLOR_KEYS:
        if color_key in colors and colors[color_key] is not None:
            color_val = colors[color_key]
            if not isinstance(color_val, str) or HEX_COLOR_RE.fullmatch(color_val) is None:
                raise ValueError(f'{label} color {color_key} must be #RRGGBB.')
    if 'advanced' in colors and colors['advanced'] is not None:
        adv = colors['advanced']
        if not isinstance(adv, dict) or len(adv) > 64:
            raise ValueError(f'{label} advanced colors must be an object with at most 64 keys.')
        for adv_key, adv_val in adv.items():
            if (
                not isinstance(adv_key, str)
                or _ADVANCED_KEY_RE.fullmatch(adv_key) is None
                or adv_key.lower() in RESERVED_CUSTOM_THEME_NAMES
            ):
                raise ValueError(f'{label} has invalid advanced color key {adv_key!r}.')
            if not isinstance(adv_val, str) or HEX_COLOR_RE.fullmatch(adv_val) is None:
                raise ValueError(f'{label} advanced color {adv_key} must be #RRGGBB.')


def _validate_style_fields(label, entry):
    if 'bgEffectColor' in entry and entry['bgEffectColor'] not in (None, ''):
        effect_color = entry['bgEffectColor']
        if not isinstance(effect_color, str) or HEX_COLOR_RE.fullmatch(effect_color) is None:
            raise ValueError(f'{label} bgEffectColor must be #RRGGBB.')
    if 'bgPattern' in entry and entry['bgPattern'] not in (None, ''):
        if entry['bgPattern'] not in BACKGROUND_PATTERNS:
            raise ValueError(f'{label} has invalid bgPattern.')
    if 'font' in entry and entry['font'] not in (None, ''):
        font = entry['font']
        if not isinstance(font, str) or THEME_FONT_RE.fullmatch(font) is None:
            raise ValueError(f'{label} font must be a valid font name (1-64 safe characters).')
    if 'density' in entry and entry['density'] not in (None, ''):
        if entry['density'] not in THEME_DENSITIES:
            raise ValueError(f'{label} density must be one of: {", ".join(THEME_DENSITIES)}.')
    if 'frosted' in entry and entry['frosted'] is not None:
        if not isinstance(entry['frosted'], bool):
            raise ValueError(f'{label} frosted must be a boolean.')
    for num_key, (low, high) in THEME_EFFECT_BOUNDS.items():
        if num_key in entry and entry[num_key] is not None:
            num_val = entry[num_key]
            if (
                isinstance(num_val, bool)
                or not isinstance(num_val, (int, float))
                or not math.isfinite(num_val)
                or not low <= num_val <= high
            ):
                raise ValueError(f'{label} {num_key} must be a number between {low} and {high}.')


def validate_custom_themes_pref(value):
    """Validate a ``custom-themes`` preference payload before persistence."""
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError('custom-themes must be a JSON object.')
    if len(value) > MAX_CUSTOM_THEMES:
        raise ValueError(f'custom-themes supports at most {MAX_CUSTOM_THEMES} themes.')
    for name, entry in value.items():
        _validate_custom_theme_slug(name)
        if not isinstance(entry, dict):
            raise ValueError(f'Custom theme {name!r} must be a JSON object.')
        unknown_keys = set(entry.keys()) - _CUSTOM_THEME_ALLOWED_KEYS
        if unknown_keys:
            raise ValueError(f'Custom theme {name!r} has unsupported keys: {", ".join(sorted(map(str, unknown_keys)))}.')
        color_subset = {k: entry[k] for k in (_CUSTOM_THEME_BASE_COLOR_KEYS | {'advanced'}) if k in entry}
        _validate_color_dict(f'Custom theme {name!r}', color_subset)
        _validate_style_fields(f'Custom theme {name!r}', entry)
    return value


def validate_theme_pref(value):
    """Validate an active ``theme`` preference payload before persistence."""
    if value is None:
        return None
    if isinstance(value, str):
        return _validate_custom_theme_slug(value)
    if not isinstance(value, dict):
        raise ValueError('theme must be a theme slug string or JSON object.')
    unknown_keys = set(value.keys()) - _ACTIVE_THEME_ALLOWED_KEYS
    if unknown_keys:
        raise ValueError(f'theme has unsupported keys: {", ".join(sorted(map(str, unknown_keys)))}.')
    if 'name' in value and value['name'] is not None:
        _validate_custom_theme_slug(value['name'])
    if 'colors' in value and value['colors'] is not None:
        _validate_color_dict('theme', value['colors'])
    _validate_style_fields('theme', value)
    return value


def normalize_theme_background(background, accent):
    if background is None:
        background = {'pattern': 'none'}
    if not isinstance(background, dict):
        raise ValueError('background must be an object with a pattern name.')
    pattern = background.get('pattern', 'none')
    if pattern == 'random':
        import random
        pattern = random.choice(BACKGROUND_PATTERNS[1:])
    if pattern not in BACKGROUND_PATTERNS:
        raise ValueError('Unknown background.pattern. Choose: ' + ', '.join(BACKGROUND_PATTERNS) + ', random.')
    result = {'bgPattern': pattern, 'bgEffectColor': accent}
    for key, low, high in (('intensity', 0, 1), ('size', .2, 3), ('speed', .05, 2.5)):
        value = background.get(key, 1)
        if isinstance(value, bool) or not isinstance(value, (float, int)) or not low <= value <= high:
            raise ValueError(f'background.{key} must be a number between {low} and {high}.')
        result['bgEffect' + key.title()] = value
    return result


def normalize_theme_colors(colors):
    if not isinstance(colors, dict):
        raise ValueError('colors must be an object with bg and accent hex colors.')
    result = {}
    for key, value in colors.items():
        if not isinstance(value, str):
            raise ValueError(f'colors.{key} must be a hex color, for example #d93025.')
        value = value.strip()
        if re.fullmatch(r'#?[0-9a-fA-F]{3}|#?[0-9a-fA-F]{6}', value) is None:
            raise ValueError(f'colors.{key}={value!r} is invalid. Use #RGB or #RRGGBB.')
        value = value.lstrip('#')
        if len(value) == 3:
            value = ''.join(c * 2 for c in value)
        result[key] = '#' + value.lower()
    if 'accent' not in result and 'red' in result:
        result['accent'] = result.pop('red')
    missing = {'bg', 'accent'} - result.keys()
    if missing:
        raise ValueError('Missing colors: ' + ', '.join(sorted(missing)) + '. Other colors are optional.')
    rgb = [int(result['bg'][i:i + 2], 16) / 255 for i in (1, 3, 5)]
    linear = [c / 12.92 if c <= .04045 else ((c + .055) / 1.055) ** 2.4 for c in rgb]
    luminance = sum(c * w for c, w in zip(linear, (.2126, .7152, .0722)))
    light_text = (1.05 / (luminance + .05)) >= ((luminance + .05) / .05)
    result.setdefault('fg', '#ffffff' if light_text else '#000000')
    # Subtle surfaces move toward the contrasting pole, independent of an
    # explicitly chosen foreground that might itself be low contrast.
    target = 255 if light_text else 0
    def surface(amount):
        return '#' + ''.join(f'{round(c * 255 * (1 - amount) + target * amount):02x}' for c in rgb)
    result.setdefault('panel', surface(.06))
    result.setdefault('border', surface(.20))
    return result
