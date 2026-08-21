# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2008-2026 Andrew Ziem.
#
# This work is licensed under the terms of the GNU GPL, version 3 or
# later.  See the COPYING file in the top-level directory.

import gettext
import locale
import os
import logging
import re

from bleachbit import IS_MAC, IS_POSIX, IS_WINDOWS

logger = logging.getLogger(__name__)

# Written by the Windows installer next to the executable, so a per-machine
# install seeds every account on the machine.
INSTALLER_LANGUAGE_FILENAME = 'installer-language.txt'

_LANGUAGE_CODE_RE = re.compile(r'\A[a-z]{2,3}(_[A-Z]{2})?\Z')


class LocaleCode:
    """Parsed locale name like 'de_DE.ISO8859-15@euro'.

    Locale names have the shape language[_territory][.codeset][@modifier].
    Missing pieces are None, not empty strings.
    """

    __slots__ = ('raw', 'language', 'territory', 'encoding', 'modifier')

    def __init__(self, raw):
        # Split '@' before '.', because a modifier may itself contain a
        # dot ('en@boldquot.header' in locale.alias).
        pre, _, modifier = raw.partition('@')
        code, _, encoding = pre.partition('.')
        language, _, territory = code.replace('-', '_').partition('_')
        self.raw = raw
        self.language = language
        self.territory = territory or None
        self.encoding = encoding or None
        self.modifier = modifier or None

    def __str__(self):
        return self.raw

    @property
    def normalized(self):
        """Return 'de_DE': language[_territory], without codeset or modifier."""
        if self.territory:
            return f'{self.language}_{self.territory}'
        return self.language

    @property
    def is_utf8(self):
        """Return whether the locale name specifies a UTF-8 codeset.

        Compared case- and punctuation-insensitively because `locale -a`
        prints '.utf8' on Linux and '.UTF-8' on macOS. A name without a
        codeset is not assumed to be UTF-8.
        """
        if not self.encoding:
            return False
        return self.encoding.replace(
            '-', '').replace('_', '').lower() == 'utf8'

    @property
    def is_special(self):
        """Return whether this is C/POSIX (with optional codeset/modifier)."""
        return self.language in ('C', 'POSIX') and self.territory is None


native_locale_names = \
    {'aa': 'Afaraf',
     'ab': 'аҧсуа бызшәа',
     'ace': 'بهسا اچيه',
     'ach': 'Acoli',
     'ae': 'avesta',
     'af': 'Afrikaans',
     'ak': 'Akan',
     'am': 'አማርኛ',
     'an': 'aragonés',
     'ang': 'Old English',
     'anp': 'Angika',
     'ar': 'العربية',
     'as': 'অসমীয়া',
     'ast': 'Asturianu',
     'av': 'авар мацӀ',
     'ay': 'aymar aru',
     'az': 'azərbaycan dili',
     'ba': 'башҡорт теле',
     'bal': 'Baluchi',
     'be': 'Беларуская мова',
     'bg': 'български език',
     'bh': 'भोजपुरी',
     'bi': 'Bislama',
     'bm': 'bamanankan',
     'bn': 'বাংলা',
     'bo': 'བོད་ཡིག',
     'br': 'brezhoneg',
     'brx': 'Bodo (India)',
     'bs': 'босански',
     'byn': 'Bilin',
     'ca': 'català',
     'ce': 'нохчийн мотт',
     'cgg': 'Chiga',
     'ch': 'Chamoru',
     'ckb': 'Central Kurdish',
     'co': 'corsu',
     'cr': 'ᓀᐦᐃᔭᐍᐏᐣ',
     'crh': 'Crimean Tatar',
     'cs': 'česky',
     'csb': 'Cashubian',
     'cu': 'ѩзыкъ словѣньскъ',
     'cv': 'чӑваш чӗлхи',
     'cy': 'Cymraeg',
     'da': 'dansk',
     'de': 'Deutsch',
     'doi': 'डोगरी; ڈوگرى',
     'dv': 'ދިވެހި',
     'dz': 'རྫོང་ཁ',
     'ee': 'Eʋegbe',
     'el': 'Ελληνικά',  # modern Greek
     'en': 'English',
     'en_AU': 'Australian English',
     'en_CA': 'Canadian English',
     'en_GB': 'British English',
     'en_US': 'United States English',
     'eo': 'Esperanto',
     'es': 'Español',
     'et': 'eesti',
     'eu': 'euskara',
     'fa': 'فارسی',
     'ff': 'Fulfulde',
     'fi': 'suomen kieli',
     'fil': 'Wikang Filipino',
     'fin': 'suomen kieli',
     'fj': 'vosa Vakaviti',
     'fo': 'føroyskt',
     'fr': 'Français',
     'frp': 'Arpitan',
     'fur': 'Frilian',
     'fy': 'Frysk',
     'ga': 'Gaeilge',
     'gd': 'Gàidhlig',
     'gez': 'Geez',
     'gl': 'galego',
     'gn': 'Avañeẽ',
     'grc': 'Ἑλληνική',  # ancient Greek
     'gu': 'Gujarati',
     'gv': 'Gaelg',
     'ha': 'هَوُسَ',
     'haw': 'Hawaiian',
     'he': 'עברית',
     'hi': 'हिन्दी',
     'hne': 'Chhattisgarhi',
     'ho': 'Hiri Motu',
     'hr': 'Hrvatski',
     'hsb': 'Upper Sorbian',
     'ht': 'Kreyòl ayisyen',
     'hu': 'Magyar',
     'hy': 'Հայերեն',
     'hz': 'Otjiherero',
     'ia': 'Interlingua',
     'id': 'Indonesian',
     'ie': 'Interlingue',
     'ig': 'Asụsụ Igbo',
     'ii': 'ꆈꌠ꒿',
     'ik': 'Iñupiaq',
     'ilo': 'Ilokano',
     'ina': 'Interlingua',
     'io': 'Ido',
     'is': 'Íslenska',
     'it': 'Italiano',
     'iu': 'ᐃᓄᒃᑎᑐᑦ',
     'iw': 'עברית',
     'ja': '日本語',
     'jv': 'basa Jawa',
     'ka': 'ქართული',
     'kab': 'Tazwawt',
     'kac': 'Jingpho',
     'kg': 'Kikongo',
     'ki': 'Gĩkũyũ',
     'kj': 'Kuanyama',
     'kk': 'қазақ тілі',
     'kl': 'kalaallisut',
     'km': 'ខ្មែរ',
     'kn': 'ಕನ್ನಡ',
     'ko': '한국어',
     'kok': 'Konkani',
     'kr': 'Kanuri',
     'ks': 'कश्मीरी',
     'ku': 'Kurdî',
     'kv': 'коми кыв',
     'kw': 'Kernewek',
     'ky': 'Кыргызча',
     'la': 'latine',
     'lb': 'Lëtzebuergesch',
     'lg': 'Luganda',
     'li': 'Limburgs',
     'ln': 'Lingála',
     'lo': 'ພາສາລາວ',
     'lt': 'lietuvių kalba',
     'lu': 'Tshiluba',
     'lv': 'latviešu valoda',
     'mai': 'Maithili',
     'mg': 'fiteny malagasy',
     'mh': 'Kajin M̧ajeļ',
     'mhr': 'Eastern Mari',
     'mi': 'te reo Māori',
     'mk': 'македонски јазик',
     'ml': 'മലയാളം',
     'mn': 'монгол',
     'mni': 'Manipuri',
     'mr': 'मराठी',
     'ms': 'بهاس ملايو',
     'mt': 'Malti',
     'my': 'ဗမာစာ',
     'na': 'Ekakairũ Naoero',
     'nb': 'Bokmål',
     'nd': 'isiNdebele',
     'nds': 'Plattdüütsch',
     'ne': 'नेपाली',
     'ng': 'Owambo',
     'nl': 'Nederlands',
     'nn': 'Norsk nynorsk',
     'no': 'Norsk',
     'nr': 'isiNdebele',
     'nso': 'Pedi',
     'nv': 'Diné bizaad',
     'ny': 'chiCheŵa',
     'oc': 'occitan',
     'oj': 'ᐊᓂᔑᓈᐯᒧᐎᓐ',
     'om': 'Afaan Oromoo',
     'or': 'ଓଡ଼ିଆ',
     'os': 'ирон æвзаг',
     'pa': 'ਪੰਜਾਬੀ',
     'pap': 'Papiamentu',
     'pau': 'a tekoi er a Belau',
     'pi': 'पाऴि',
     'pl': 'polski',
     'ps': 'پښتو',
     'pt': 'Português',
     'pt_BR': 'Português do Brasil',
     'qu': 'Runa Simi',
     'rm': 'rumantsch grischun',
     'rn': 'Ikirundi',
     'ro': 'română',
     'ru': 'Pусский',
     'rw': 'Ikinyarwanda',
     'sa': 'संस्कृतम्',
     'sat': 'ᱥᱟᱱᱛᱟᱲᱤ',
     'sc': 'sardu',
     'sd': 'सिन्धी',
     'se': 'Davvisámegiella',
     'sg': 'yângâ tî sängö',
     'shn': 'Shan',
     'si': 'සිංහල',
     'sk': 'slovenčina',
     'sl': 'slovenščina',
     'sm': 'gagana faa Samoa',
     'sn': 'chiShona',
     'so': 'Soomaaliga',
     'sq': 'Shqip',
     'sr': 'Српски',
     'ss': 'SiSwati',
     'st': 'Sesotho',
     'su': 'Basa Sunda',
     'sv': 'svenska',
     'sw': 'Kiswahili',
     'ta': 'தமிழ்',
     'te': 'తెలుగు',
     'tet': 'Tetum',
     'tg': 'тоҷикӣ',
     'th': 'ไทย',
     'ti': 'ትግርኛ',
     'tig': 'Tigre',
     'tk': 'Türkmen',
     'tl': 'ᜏᜒᜃᜅ᜔ ᜆᜄᜎᜓᜄ᜔',
     'tn': 'Setswana',
     'to': 'faka Tonga',
     'tr': 'Türkçe',
     'ts': 'Xitsonga',
     'tt': 'татар теле',
     'tw': 'Twi',
     'ty': 'Reo Tahiti',
     'ug': 'Uyghur',
     'uk': 'Українська',
     'ur': 'اردو',
     'uz': 'Ўзбек',
     've': 'Tshivenḓa',
     'vi': 'Tiếng Việt',
     'vo': 'Volapük',
     'wa': 'walon',
     'wae': 'Walser',
     'wal': 'Wolaytta',
     'wo': 'Wollof',
     'xh': 'isiXhosa',
     'yi': 'ייִדיש',
     'yo': 'Yorùbá',
     'za': 'Saɯ cueŋƅ',
     'zh': '中文',
     'zh_CN': '中文',
     'zh_TW': '中文',
     'zu': 'isiZulu'}


def get_supported_language_codes():
    """Return list of supported languages as language codes

    Supported means a translation may be available.
    """
    supported_langs = []
    # Use local import to avoid circular import.
    from bleachbit import locale_dir
    # The locale_dir may not exist, especially on Windows.
    if not os.path.isdir(locale_dir):
        return ['en_US', 'en']
    lang_codes = sorted(set(os.listdir(locale_dir) + ['en_US', 'en']))
    for lang in lang_codes:
        if lang in ('en', 'en_US'):
            supported_langs.append(lang)
            continue
        if os.path.isdir(os.path.join(locale_dir, lang)):
            try:
                translation = gettext.translation(
                    'bleachbit', locale_dir, languages=[lang])
                if translation:
                    supported_langs.append(lang)
            except FileNotFoundError:
                # System locale directories may only contain other apps' catalogs.
                continue
            except Exception as e:
                # a damaged catalog must not stop the startup
                logger.warning('Skipping the %s translation: %s', lang, e)
    return supported_langs


def get_supported_language_code_name_dict():
    """Return dictionary of supported languages as language codes and names

    Supported means a translation is available.
    """
    supported_langs = {}
    for lang in get_supported_language_codes():
        supported_langs[lang] = native_locale_names.get(lang, None)
    return supported_langs


def find_supported_language_code(lang_code, supported_codes):
    """Return the supported language code best matching lang_code.

    lang_code is a detected code like 'en_US' or 'hi_IN', and
    supported_codes is an iterable of codes like 'en', 'en_US', 'hi'.

    For example, 'hi_IN' matches 'hi', 'en-US' matches 'en_US', and
    'pt' may match 'pt_BR'.

    Returns None if there is no match.
    """
    if not lang_code:
        return None
    loc = LocaleCode(lang_code)
    if not loc.language or loc.is_special or len(loc.language) < 2:
        return None
    codes = list(supported_codes)
    # Try the full code ('hi_IN'), then the primary subtag ('hi').
    lowered = {code.lower(): code for code in codes}
    for candidate in (lang_code, loc.normalized, loc.language):
        if candidate in codes:
            return candidate
        if candidate.lower() in lowered:
            return lowered[candidate.lower()]
    # Try a supported regional variant like 'pt_BR' for 'pt'. Prefer the
    # variant whose region is implied by the detected code's region or
    # script subtags: 'zh_Hant_TW', 'zh_Hant', and 'zh_HK' all imply
    # Traditional Chinese, so they match 'zh_TW' rather than 'zh_CN'.
    subtags = set(loc.normalized.lower().split('_')[1:])
    if subtags & {'hant', 'tw', 'hk', 'mo'}:
        preferred_region = 'tw'
    elif loc.territory:
        preferred_region = loc.territory.lower().rsplit('_', 1)[-1]
    else:
        preferred_region = None
    prefix = loc.language.lower() + '_'
    first_match = None
    for code in codes:
        if not code.lower().startswith(prefix):
            continue
        if first_match is None:
            first_match = code
        if preferred_region and code.lower() == prefix + preferred_region:
            return code
    return first_match


_UNSET = object()

# locale.getlocale() reports whatever setlocale() set, so the real system
# locale is captured here before setup_translation() forces a language.
_locale_fallback = _UNSET


def _get_locale_fallback():
    """Return the system locale as seen before setup_translation() ran."""
    # Captured once per process.
    # pylint: disable-next=global-statement
    global _locale_fallback
    if _locale_fallback is _UNSET:
        # locale.getlocale() can raise ValueError for a locale name it
        # cannot normalize.
        try:
            _locale_fallback = locale.getlocale()[0]
        except ValueError:
            _locale_fallback = None
    return _locale_fallback


def normalize_locale_code(code):
    """Return the language code normalized like 'en_US'.

    Strips the codeset ('.UTF-8') and modifier ('@latin'), and converts
    hyphens to underscores, so a BCP 47 code like 'en-US' matches the
    underscore form used in locale directory names.
    """
    return LocaleCode(code).normalized


def get_installer_language_code():
    """Return the language code chosen in the installer

    Returns None when the file is missing, malformed, or names a language
    without an installed translation.
    """
    from bleachbit import bleachbit_exe_path
    fn = os.path.join(bleachbit_exe_path, INSTALLER_LANGUAGE_FILENAME)
    try:
        with open(fn, 'rb') as f:
            raw = f.read(64)
    except FileNotFoundError:
        return None
    except OSError as e:
        logger.warning('Error reading %s: %s', fn, e)
        return None
    # NSIS may write ANSI, UTF-8, or UTF-16LE, but the code is ASCII either way
    code = raw.replace(b'\x00', b'').decode('ascii', 'ignore').strip()
    if not _LANGUAGE_CODE_RE.match(code):
        logger.warning('Invalid language code in %s: %s', fn, code)
        return None
    if code not in get_supported_language_codes():
        logger.info('Translation for installer language %s is not installed.',
                    code)
        return None
    return code


def get_active_language_code():
    """Return the language ID to use for translations

    The language ID is a code like: en, en_US, nds, C

    There may be an underscore or no underscore. The first part may
    contain two or three letters.

    There will not be a dot like `en_US.UTF-8`.
    """
    try:
        from bleachbit.Options import options
    except ImportError:
        logger.error("Failed to get language options")
    else:
        if not options.get('auto_detect_lang') and options.has_option('forced_language') and options.get('forced_language'):
            return normalize_locale_code(options.get('forced_language'))
    # locale.getdefaultlocale() will be removed in Python 3.15, so
    # use getlocale() instead.
    # However, on Windows, getlocale() may return values like
    # 'English_United States' instead of RFC1766 codes.
    if IS_WINDOWS:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        lcid = kernel32.GetUserDefaultLCID()
        # Convert Windows LCID (e.g., 1033) to RFC1766 (e.g., en-US).
        user_locale = normalize_locale_code(
            locale.windows_locale.get(lcid, ''))
    else:
        # On macOS, locale.getlocale() always returns *something* (e.g.
        # a built-in default) even with no LANG/LC_ALL in the
        # environment at all, so its truthiness cannot detect "nothing
        # was explicitly set". Check os.environ directly instead: if the
        # caller (a shell, a test suite) put LANG/LC_ALL/LC_MESSAGES
        # there on purpose, honor it via locale.getlocale(); otherwise
        # (Finder launches the app with none of these set) prefer the
        # real system preference from AppleLocale.
        env_locale_set = any(
            os.environ.get(name) for name in ("LC_ALL", "LC_MESSAGES", "LANG"))
        if IS_MAC and not env_locale_set:
            from bleachbit.Mac import get_macos_locale
            user_locale = get_macos_locale()
        elif env_locale_set:
            # Read the environment variables instead of
            # locale.getlocale(), which reports the locale set by
            # locale.setlocale() in setup_translation().  Without this,
            # after manually forcing a language once, the detected
            # language would stay stuck on the forced language even
            # after re-enabling auto-detection.
            # LANGUAGE is deliberately not read: setup_translation()
            # sets it on POSIX, so it has the same problem.
            user_locale = None
            for name in ("LC_ALL", "LC_MESSAGES", "LANG"):
                env_value = os.environ.get(name)
                if env_value:
                    candidate = normalize_locale_code(env_value)
                    if len(candidate) >= 2 or candidate == 'C':
                        user_locale = candidate
                        break
        else:
            # Not locale.getlocale(): setlocale() has already poisoned it.
            user_locale = _get_locale_fallback()

    if not user_locale:
        user_locale = 'C'
        logger.warning("no default locale found.  Assuming '%s'", user_locale)

    loc = LocaleCode(user_locale)
    if loc.encoding or loc.modifier:
        # This should never happen.
        logger.warning(
            'locale contains a codeset or modifier: %s', user_locale)
        user_locale = loc.normalized

    assert isinstance(user_locale, str)
    assert len(
        user_locale) >= 2 or user_locale == 'C', f"user_locale: {user_locale}"

    return user_locale


# Bumped by every setup_translation(), so callers can tell it ran again
translation_generation = 0


def setup_translation():
    """Do a one-time setup of translations"""
    # Translation setup runs once per process.
    # pylint: disable-next=global-statement
    global attempted_setup_translation, t, translation_generation
    attempted_setup_translation = True
    translation_generation += 1
    # Use local import to avoid circular import.
    from bleachbit import locale_dir
    # On POSIX, capture the system locale before setlocale() below poisons
    # getlocale(). This must precede get_active_language_code(), which
    # returns early on a forced language without capturing it.
    if IS_POSIX:
        _get_locale_fallback()
    user_locale = get_active_language_code()
    logger.debug("user_locale: %s, locale_dir: %s", user_locale, locale_dir)
    assert isinstance(user_locale, str)
    assert isinstance(locale_dir, str), f"locale_dir: {locale_dir}"
    text_domain = 'bleachbit'
    # gettext falls back only to the bare language, so zh_HK would miss the
    # shipped zh_TW. English is the source language and has no catalog.
    translation_locale = user_locale
    loc = LocaleCode(user_locale)
    if not loc.is_special and loc.language != 'en' and \
            not gettext.find(text_domain, locale_dir, [user_locale]):
        translation_locale = find_supported_language_code(
            user_locale, get_supported_language_codes()) or user_locale
    try:
        t = gettext.translation(
            domain=text_domain, localedir=locale_dir, languages=[translation_locale], fallback=True)
    except Exception as e:
        # fallback=True handles missing catalogs only. A damaged catalog
        # can raise several different parsing errors. Skip it for GTK too.
        logger.warning('Skipping the %s translation: %s',
                       translation_locale, e)
        t = None
        translation_locale = 'en'
    if IS_WINDOWS and user_locale:
        os.environ['LANG'] = translation_locale
    elif IS_POSIX and user_locale:
        # GLib's own g_get_language_names() (used by Gtk.Builder to
        # translate .ui files like the hamburger menu) reads LANGUAGE
        # directly from the environment with top priority -- it does
        # not consult locale.setlocale()'s C-level locale state at
        # all, so without this, a Gtk.Builder-loaded menu stays frozen
        # in whatever locale the OS environment happened to have at
        # process launch (e.g. always the real macOS AppleLocale
        # preference), never following a later in-app language change.
        # Confirmed by hand: without setting this, the app-menu.ui
        # hamburger menu stayed in Spanish through three different
        # manually-selected languages and a full app restart, on a
        # machine whose real System Settings > Language is Spanish;
        # setting it here made it follow the selected language
        # immediately.
        #
        # Only LANGUAGE is set, deliberately not LANG/LC_ALL: LANGUAGE
        # is a GNU gettext-specific extension used purely as a
        # translation-priority hint and has no effect on the process's
        # actual C locale/encoding, whereas LANG/LC_ALL are read by
        # every other locale-aware consumer in the process, including
        # any subprocess spawned afterward -- and a bare code without
        # an explicit encoding (which GLib's own parsing of these
        # variables specifically requires; a '.UTF-8' suffix breaks it,
        # verified by hand) crashed a subprocess Python interpreter
        # started later with 'Fatal Python error:
        # config_get_locale_encoding: ... nl_langinfo(CODESET) failed'
        # when this was tried with LANG/LC_ALL instead.
        os.environ['LANGUAGE'] = translation_locale
    # bindtextdomain() is for C gettext consumers (e.g., Gtk.Builder
    # translating .ui files). CLI/TUI processes have no consumer.
    from bleachbit.GtkShim import is_gtk_loaded
    gtk_loaded = is_gtk_loaded()
    if gtk_loaded and hasattr(locale, 'bindtextdomain'):
        locale.bindtextdomain(text_domain, locale_dir)
        locale.textdomain(text_domain)
    elif gtk_loaded and IS_WINDOWS:
        from bleachbit.Windows import flush_gettext_cache, load_i18n_dll
        libintl = load_i18n_dll()
        if not libintl:
            logger.error(
                'The internationalization library is not available.')
            return
        assert isinstance(text_domain, str)
        encoded_domain = text_domain.encode('utf-8')
        # wbindtextdomain(char, wchar): first parameter is encoded
        if hasattr(libintl, 'libintl_wbindtextdomain'):
            libintl.libintl_wbindtextdomain(encoded_domain, locale_dir)
            libintl.textdomain(encoded_domain)
            libintl.bind_textdomain_codeset(encoded_domain, b'UTF-8')
            # Without this flush, Gtk.Builder / g_dgettext keep serving the
            # .mo loaded for the previous language for the rest of the
            # process (issue #1801). Env-var changes and re-binding the
            # domain are not enough on the Windows gettext build.
            if not flush_gettext_cache(libintl):
                logger.warning(
                    'Failed to flush gettext cache; the GUI may stay in the '
                    'previous language.')
        else:
            logger.error(
                'The function wbindtextdomain() is not available.')

        # Log for debugging
        logger.debug("Windows translation domain set to: %s, dir: %s",
                     text_domain, locale_dir)
    elif gtk_loaded and IS_MAC:
        # Python builds for macOS lack locale.bindtextdomain(), so call
        # libintl directly, so Gtk.Builder finds bleachbit.mo translations.
        # Import here because bleachbit.Mac imports this module.
        from bleachbit.Mac import bind_libintl_domain
        if not bind_libintl_domain(text_domain, locale_dir):
            logger.warning('Failed to bind the translation domain; '
                           'the GUI may not be translated.')
    elif gtk_loaded:
        logger.warning('The function bindtextdomain() is not available.')

    # locale.setlocale() on Linux will throw an exception if the locale is not
    # available, so find the best matching locale. When set, Gtk.Builder is
    # translated.
    # On Windows, locale.setlocale() accepts any values without raising an exception.
    if IS_POSIX:
        from bleachbit.Unix import find_best_locale
        setlocale_local = find_best_locale(user_locale)
        if 'C' == setlocale_local and not user_locale == 'C':
            logger.warning(
                'locale %s is not available. You may wish to run sudo locale-gen to generate it, or set LC_ALL=C.', user_locale)
        try:
            locale.setlocale(locale.LC_ALL, setlocale_local)
        except locale.Error as e:
            logger.error('locale.setlocale(%s): %s:', setlocale_local, e)


def get_text(text):
    """Return translated string

    The name has an underscore to avoid conflicting with gettext module.
    """
    if not attempted_setup_translation:
        setup_translation()
    if not t:
        return text
    return t.gettext(text)


def nget_text(singular, plural, n):
    """Return translated string with plural variant"""
    if not attempted_setup_translation:
        setup_translation()
    if not t:
        if 1 == n:
            return singular
        return plural
    return t.ngettext(singular, plural, n)


def pget_text(msgctxt, msgid):
    """Return translated string with context

    Example context is button
    """
    if not attempted_setup_translation:
        setup_translation()
    if not t:
        return msgid
    return t.pgettext(msgctxt, msgid)


attempted_setup_translation = False
t = None
