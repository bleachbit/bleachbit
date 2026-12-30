# vim: ts=4:sw=4:expandtab

# BleachBit
# Copyright (C) 2008-2025 Andrew Ziem
# https://www.bleachbit.org
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.


"""
Cross-platform, special cleaning operations
"""

# standard library imports
import contextlib
import errno
import json
import logging
import os
import stat
from urllib.parse import quote, urlparse, urlunparse


# local application imports
from bleachbit import FileUtilities, IS_WINDOWS
from bleachbit.FileUtilities import SQLITE_BUSY_TIMEOUT
from bleachbit.General import reject_xml_dtd
from bleachbit.Options import options

logger = logging.getLogger(__name__)

# SQLite primary result code for "unable to open database file".
SQLITE_CANTOPEN = 14


def __get_chrome_history(path, fn='History'):
    """Get Google Chrome or Chromium history version.

    'path' is name of any file in same directory"""
    path_history = os.path.join(os.path.dirname(path), fn)
    ver = get_sqlite_int(
        path_history, "select value from meta where key='version'")[0]
    if ver <= 1:
        raise RuntimeError(f'unexpected Chrome history version: {ver}')
    return ver


def _sqlite_uri(pathname, mode=None):
    """Return a safe SQLite file: URI for pathname.

    The path is percent-encoded so a character such as '?' cannot be
    misparsed as the start of the URI query and defeat the mode. mode is
    an optional open mode ('ro', 'rw', ...); None omits it (default rwc).
    """
    assert isinstance(pathname, str)
    abs_path = os.path.abspath(pathname)
    if IS_WINDOWS:
        abs_path = abs_path.replace('\\', '/')
    # quote() encodes a str as UTF-8, which may not be the filesystem
    # encoding and fails on undecodable (surrogate-escaped) bytes.
    quoted = quote(os.fsencode(abs_path), safe='/:')
    if quoted.startswith('//'):
        # An empty authority keeps SQLite from reading the server of a UNC
        # path as the URI authority, which it rejects.
        quoted = '//' + quoted
    uri = f'file:{quoted}'
    if mode:
        uri += f'?mode={mode}'
    return uri


def _sqlite_readonly_uri(pathname):
    """Return a proper SQLite URI for read-only access to pathname"""
    return _sqlite_uri(pathname, 'ro')


def _sqlite_connect_readonly(pathname):
    """Open a SQLite database for read-only queries.

    A mode=ro open cannot materialize the -shm/-wal files a WAL-mode
    database needs. Some SQLite builds (e.g., Apple SQLite on macOS)
    then fail with SQLITE_CANTOPEN once the last writer closes cleanly,
    so retry with mode=rw and let SQLite create the sidecars; callers
    still issue only reads.
    """
    import sqlite3
    conn = None
    try:
        conn = sqlite3.connect(
            _sqlite_readonly_uri(pathname), uri=True,
            timeout=SQLITE_BUSY_TIMEOUT)
        # The first read materializes the WAL index, so a deferred
        # SQLITE_CANTOPEN surfaces here rather than at the caller's own
        # query.
        conn.execute('select 1 from sqlite_master limit 1;')
        return conn
    except sqlite3.Error as exc:
        if conn is not None:
            conn.close()
        # Retry only for the WAL sidecar failure: a locked database
        # must report the lock without a second probe.
        if (not isinstance(exc, sqlite3.OperationalError)
                or 'unable to open database file' not in str(exc)
                or not os.path.exists(pathname)):
            raise
    conn = sqlite3.connect(
        _sqlite_uri(pathname, 'rw'), uri=True, timeout=SQLITE_BUSY_TIMEOUT)
    try:
        conn.execute('select 1 from sqlite_master limit 1;')
    except sqlite3.Error:
        conn.close()
        raise
    return conn


def _quote_sqlite_identifier(name):
    """Return a safely-quoted SQLite identifier."""
    if not isinstance(name, str):
        raise TypeError('SQLite identifier must be a string')
    return '"' + name.replace('"', '""') + '"'


def _escape_sqlite_str_literal(value):
    """Escape a value for use in a single-quoted SQLite string literal.

    Double quotes are an identifier in standard SQL; SQLite only accepts
    them as a string when built with SQLITE_DQS enabled.
    """
    return value.replace("'", "''")


def sqlite_table_exists(pathname, table):
    """Check whether a table exists in the SQLite database

    Returns True if the table exists, False if it does not.

    Raises PermissionError if the file exists but cannot be opened, and
    sqlite3.OperationalError if it is locked.
    """
    # In FreeBSD, sqlite3 is a separate package
    import sqlite3
    cmd = "select name from sqlite_master where type='table' and name=?;"
    try:
        with contextlib.closing(
                _sqlite_connect_readonly(pathname)) as conn:
            if conn.execute(cmd, (table,)).fetchone():
                return True
    except sqlite3.OperationalError as exc:
        if not os.path.exists(pathname):
            return False
        # SQLITE_CANTOPEN (14) and extended variants are raised when
        # Norton blocks access to browser cookies. The primary code
        # is the low byte.
        # sqlite_errorcode requires Python 3.11+, which is satisfied on
        # Windows where the antivirus issue occurs.
        errorcode = getattr(exc, 'sqlite_errorcode', None)
        if errorcode is not None and (errorcode & 0xff) == SQLITE_CANTOPEN:
            # Worker shows prettier message for PermissionError
            raise PermissionError(
                errno.EACCES,
                f"Cannot open database file (possibly blocked by "
                f"antivirus or another process): {pathname}",
                pathname) from exc
        # A locked database is not a missing table
        raise
    return False


def _sqlite_is_valid_database(pathname):
    """Return boolean indicating whether pathname points to a readable SQLite database."""
    import sqlite3
    try:
        with contextlib.closing(
                _sqlite_connect_readonly(pathname)) as conn:
            conn.execute('select 1 from sqlite_master limit 1;')
            return True
    except (sqlite3.DatabaseError, sqlite3.OperationalError) as exc:
        if str(exc).startswith('database is locked'):
            raise
        return False


def __shred_sqlite_char_columns(table, cols=None, where="", path=None):
    """Create an SQL command to shred character columns"""
    if path and not sqlite_table_exists(path, table):
        return ""
    cmd = ""
    if not where:
        # If None, set to empty string.
        where = ""
    quoted_table = _quote_sqlite_identifier(table)
    if cols and options.get('shred'):
        for blob_type in ('randomblob', 'zeroblob'):
            updates = [f'{_quote_sqlite_identifier(col)} = '
                       f'{blob_type}(length({_quote_sqlite_identifier(col)}))'
                       for col in cols]
            cmd += f"update or ignore {quoted_table} set {', '.join(updates)} {where};"
    cmd += f"delete from {quoted_table} {where};"
    return cmd


def get_sqlite_int(path, sql, parameters=()):
    """Run SQL on database in 'path' and return the integers"""
    def row_factory(_cursor, row):
        """Convert row to integer"""
        return int(row[0])
    return _get_sqlite_values(path, sql, row_factory, parameters)


def _get_sqlite_values(path, sql, row_factory=None, parameters=()):
    """Run SQL on database in 'path' and return the integers"""
    with contextlib.closing(
            _sqlite_connect_readonly(path)) as conn:
        if row_factory is not None:
            conn.row_factory = row_factory
        cursor = conn.execute(sql, parameters)
        return cursor.fetchall()


def delete_chrome_autofill(path):
    """Delete autofill table in Chromium/Google Chrome 'Web Data' database"""
    cols = ('name', 'value', 'value_lower')
    cmds = __shred_sqlite_char_columns('autofill', cols, path=path)

    # autofill_profile_* existed for years until Google Chrome stable released August 2023
    cols = ('first_name', 'middle_name', 'last_name', 'full_name')
    cmds += __shred_sqlite_char_columns(
        'autofill_profile_names', cols, path=path)
    cmds += __shred_sqlite_char_columns('autofill_profile_emails',
                                        ('email',), path=path)
    cmds += __shred_sqlite_char_columns('autofill_profile_phones',
                                        ('number',), path=path)
    cols = ('company_name', 'street_address', 'dependent_locality',
            'city', 'state', 'zipcode', 'country_code')
    cmds += __shred_sqlite_char_columns('autofill_profiles', cols, path=path)

    # local_addresses* appeared in Google Chrome stable versions released August 2023
    cols = ('guid', 'use_count', 'use_date', 'date_modified',
            'language_code', 'label', 'initial_creator_id', 'last_modifier_id')
    cmds += __shred_sqlite_char_columns('local_addresses', cols, path=path)

    cols = ('guid', 'type', 'value', 'verification_status')
    cmds += __shred_sqlite_char_columns(
        'local_addresses_type_tokens', cols, path=path)

    # Later versions. Version 133 merged the local and account addresses.
    for table in ('addresses', 'address_type_tokens', 'autocomplete'):
        cmds += __shred_sqlite_char_columns(table, path=path)

    cols = (
        'company_name', 'street_address', 'address_1', 'address_2', 'address_3', 'address_4',
        'postal_code', 'country_code', 'language_code', 'recipient_name', 'phone_number')
    cmds += __shred_sqlite_char_columns('server_addresses', cols, path=path)
    FileUtilities.execute_sqlite3(path, cmds)


def delete_chrome_databases_db(path):
    """Delete remote HTML5 cookies (avoiding extension data) from the Databases.db file"""
    cols = ('origin', 'name', 'description')
    where = "where origin not like 'chrome-%'"
    cmds = __shred_sqlite_char_columns('Databases', cols, where, path)
    FileUtilities.execute_sqlite3(path, cmds)


def delete_chrome_favicons(path):
    """Delete Google Chrome and Chromium favicons not use in in history for bookmarks"""

    path_history = os.path.join(os.path.dirname(path), 'History')
    FileUtilities.check_below(os.path.dirname(path), path_history)
    if os.path.exists(path_history):
        ver = __get_chrome_history(path)
    else:
        # assume it's the newer version
        ver = 38
    cmds = ""

    if ver >= 4:
        # Version 4 includes Chromium 12
        # Version 20 includes Chromium 14, Google Chrome 15, Google Chrome 19
        # Version 22 includes Google Chrome 20
        # Version 25 is Google Chrome 26
        # Version 26 is Google Chrome 29
        # Version 28 is Google Chrome 30
        # Version 29 is Google Chrome 37
        # Version 32 is Google Chrome 51
        # Version 36 is Google Chrome 60
        # Version 38 is Google Chrome 64
        # Version 42 is Google Chrome 79

        # icon_mapping
        cols = ('page_url',)
        where = None
        if os.path.exists(path_history):
            cmds += f"attach database '{_escape_sqlite_str_literal(path_history)}' as History;"
            where = "where page_url not in (select distinct url from History.urls)"
        cmds += __shred_sqlite_char_columns('icon_mapping', cols, where, path)

        # favicon images
        cols = ('image_data', )
        where = "where icon_id not in (select distinct icon_id from icon_mapping)"
        cmds += __shred_sqlite_char_columns('favicon_bitmaps',
                                            cols, where, path)

        # favicons
        # Google Chrome 30 (database version 28): image_data moved to table
        # favicon_bitmaps
        if ver < 28:
            cols = ('url', 'image_data')
        else:
            cols = ('url', )
        where = "where id not in (select distinct icon_id from icon_mapping)"
        cmds += __shred_sqlite_char_columns('favicons', cols, where, path)
    elif 3 == ver:
        # Version 3 includes Google Chrome 11

        cols = ('url', 'image_data')
        where = None
        if os.path.exists(path_history):
            cmds += f"attach database '{_escape_sqlite_str_literal(path_history)}' as History;"
            where = "where id not in(select distinct favicon_id from History.urls)"
        cmds += __shred_sqlite_char_columns('favicons', cols, where, path)
    else:
        raise RuntimeError(f'{path} is version {ver}')

    FileUtilities.execute_sqlite3(path, cmds)


def delete_chrome_history(path):
    """Clean history from History and Favicon files without affecting bookmarks"""
    if not os.path.exists(path):
        logger.debug(
            'aborting delete_chrome_history() because history does not exist: %s', path)
        return
    cols = ('url', 'title')
    where = ""
    ids_int = get_chrome_bookmark_ids(path)
    if ids_int:
        ids_str = ",".join([str(id0) for id0 in ids_int])
        where = f"where id not in ({ids_str})"
    cmds = __shred_sqlite_char_columns('urls', cols, where, path)
    if cmds:  # the urls table exists
        # Reset the visit statistics of the bookmarked URLs kept above, as
        # for Firefox. last_visit_time is NOT NULL.
        cmds += "update urls set visit_count=0, typed_count=0, last_visit_time=0;"
    cmds += __shred_sqlite_char_columns('visits', path=path)
    # Google Chrome 79 no longer has lower_term in keyword_search_terms
    cols = ('term',)
    cmds += __shred_sqlite_char_columns('keyword_search_terms',
                                        cols, path=path)
    ver = __get_chrome_history(path)
    if ver >= 20:
        # downloads, segments, segment_usage first seen in Chrome 14,
        #   Google Chrome 15 (database version = 20).
        # Google Chrome 30 (database version 28) doesn't have full_path, but it
        # does have current_path and target_path
        if ver >= 28:
            cmds += __shred_sqlite_char_columns(
                'downloads', ('current_path', 'target_path'), path=path)
            cmds += __shred_sqlite_char_columns(
                'downloads_url_chains', ('url', ), path=path)
        else:
            cmds += __shred_sqlite_char_columns(
                'downloads', ('full_path', 'url'), path=path)
        cmds += __shred_sqlite_char_columns('segments', ('name',), path=path)
        cmds += __shred_sqlite_char_columns('segment_usage', path=path)
    # Search terms, URLs and labels stored per visit. No column names, since
    # they differ between versions.
    for table in ('content_annotations', 'context_annotations', 'clusters',
                  'clusters_and_visits', 'cluster_keywords',
                  'cluster_visit_duplicates', 'visited_links', 'visit_source'):
        cmds += __shred_sqlite_char_columns(table, path=path)
    FileUtilities.execute_sqlite3(path, cmds)


def delete_chrome_keywords(path):
    """Delete keywords table in Chromium/Google Chrome 'Web Data' database"""
    cols = ('short_name', 'keyword', 'favicon_url',
            'originating_url', 'suggest_url')
    where = "where not date_created = 0"
    cmds = __shred_sqlite_char_columns('keywords', cols, where, path)
    cmds += "update keywords set usage_count = 0;"
    ver = __get_chrome_history(path, 'Web Data')
    if 43 <= ver < 49:
        # keywords_backup table first seen in Google Chrome 17 / Chromium 17
        # which is Web Data version 43.
        # In Google Chrome 25, the table is gone.
        cmds += __shred_sqlite_char_columns('keywords_backup',
                                            cols, where, path)
        cmds += "update keywords_backup set usage_count = 0;"

    FileUtilities.execute_sqlite3(path, cmds)


def delete_office_registrymodifications(path):
    """Erase LibreOffice 3.4 and Apache OpenOffice.org 3.4 MRU in registrymodifications.xcu"""
    # Keep minidom out of module scope: Special is on the CLI and GUI startup
    # paths, and this is the only function that needs it.
    import xml.dom.minidom  # pylint: disable=import-outside-toplevel
    with open(path, 'rb') as f:
        data = f.read()
    reject_xml_dtd(data, 'registrymodifications.xcu')
    dom1 = xml.dom.minidom.parseString(data)
    modified = False
    pathprefix = '/org.openoffice.Office.Histories/Histories/'
    for node in dom1.getElementsByTagName("item"):
        if not node.hasAttribute("oor:path"):
            continue
        if not node.getAttribute("oor:path").startswith(pathprefix):
            continue
        node.parentNode.removeChild(node)
        node.unlink()
        modified = True
    if modified:
        with FileUtilities.open_for_overwrite(path, encoding='utf-8') as xml_file:
            dom1.writexml(xml_file)


def delete_mozilla_url_history(path):
    """Delete URL history in Mozilla places.sqlite (Firefox 3 and family)"""

    import sqlite3
    if not os.path.exists(path):
        raise sqlite3.DatabaseError(f"{path} does not exist")

    if os.path.getsize(path) == 0:
        raise sqlite3.DatabaseError(f"{path} is an empty file")

    if not _sqlite_is_valid_database(path):
        raise sqlite3.DatabaseError(f"{path} is not a valid SQLite database")

    cmds = ""

    have_places = sqlite_table_exists(path, 'moz_places')

    if have_places:
        # delete the URLs in moz_places
        places_suffix = "where id in (select " \
            "moz_places.id from moz_places " \
            "left join moz_bookmarks on moz_bookmarks.fk = moz_places.id " \
            "where moz_bookmarks.id is null); "

        cols = ('url', 'rev_host', 'title')
        cmds += __shred_sqlite_char_columns('moz_places',
                                            cols, places_suffix, path)

        # For any bookmarks that remain in moz_places, reset the non-character values.
        cmds += "update moz_places set visit_count=0, frecency=-1, last_visit_date=null;"

        # delete any orphaned annotations in moz_annos
        annos_suffix = "where id in (select moz_annos.id " \
            "from moz_annos " \
            "left join moz_places " \
            "on moz_annos.place_id = moz_places.id " \
            "where moz_places.id is null); "

        cmds += __shred_sqlite_char_columns(
            'moz_annos', ('content', ), annos_suffix, path)

    # Delete any orphaned favicons.
    # Firefox 78 no longer has a table named moz_favicons, and it no
    # longer has a column favicon_id in the table moz_places. This
    # change probably happened before version 78.
    if have_places and sqlite_table_exists(path, 'moz_favicons'):
        fav_suffix = "where id not in (select favicon_id " \
            "from moz_places where favicon_id is not null ); "
        cols = ('url', 'data')
        cmds += __shred_sqlite_char_columns('moz_favicons',
                                            cols, fav_suffix, path)

    # Delete orphaned origins.
    if have_places and sqlite_table_exists(path, 'moz_origins'):
        origins_where = 'where id not in (select distinct origin_id from moz_places)'
        cmds += __shred_sqlite_char_columns('moz_origins',
                                            ('host',), origins_where, path)
        # For any remaining origins, reset the statistic.
        cmds += "update moz_origins set frecency=-1;"

    # Pale Moon and older Firefox versions store folder usage as annotations.
    if sqlite_table_exists(path, 'moz_anno_attributes'):
        cmds += __shred_sqlite_char_columns(
            'moz_items_annos', ('content',),
            "where anno_attribute_id in (select id from moz_anno_attributes "
            "where name = 'bookmarkPropertiesDialog/folderLastUsed')", path)

    if sqlite_table_exists(path, 'moz_meta'):
        # Firefox migrated the annotation to a different key than it uses today.
        cmds += __shred_sqlite_char_columns(
            'moz_meta', ('value',),
            "where key like 'origin_frecency_%' or key in "
            "('bookmarks/lastusedfolders', 'places/bookmarks/edit/lastusedfolder')")

    # Delete all history visits.
    if sqlite_table_exists(path, "moz_historyvisits"):
        cmds += "delete from moz_historyvisits;"

    # Delete all input history, including searches such as '*example'
    # that point to bookmarks. Nothing else references this table.
    cmds += __shred_sqlite_char_columns('moz_inputhistory',
                                        ('input',), path=path)

    # Viewing times and search terms, which point to moz_places rows
    for table in ('moz_places_metadata', 'moz_places_metadata_search_queries'):
        cmds += __shred_sqlite_char_columns(table, path=path)

    # delete the whole moz_hosts table
    # Reference: https://bugzilla.mozilla.org/show_bug.cgi?id=932036
    # Reference:
    # https://support.mozilla.org/en-US/questions/937290#answer-400987
    if sqlite_table_exists(path, 'moz_hosts'):
        cmds += __shred_sqlite_char_columns('moz_hosts', ('host',), path=path)
        cmds += "delete from moz_hosts;"

    # execute the commands
    FileUtilities.execute_sqlite3(path, cmds)


def _remove_path_from_url(url):
    """Prepare URL for comparison in delete_mozilla_favicons()"""
    prefix = 'fake-favicon-uri:'
    if url.startswith(prefix):
        url = url[len(prefix):]
    url = urlparse(url)
    if not url.netloc:
        return url.geturl()
    return urlunparse((url.scheme, url.netloc, '', '', '', ''))


def delete_mozilla_favicons(path):
    """Delete favorites icons in Mozilla places.favicons

    Bookmarks are not deleted."""

    cmds = ""

    places_path = os.path.join(os.path.dirname(path), 'places.sqlite')
    # A link at the sibling is refused like one at the path itself
    FileUtilities.check_below(os.path.dirname(path), places_path)
    if not os.path.exists(places_path):
        # attach would create an empty one
        raise FileNotFoundError(
            errno.ENOENT, os.strerror(errno.ENOENT), places_path)
    cmds += f"attach database '{_escape_sqlite_str_literal(places_path)}' as places;"

    bookmarked_urls_query = ("select url from {db}moz_places where id in "
                             "(select distinct fk from {db}moz_bookmarks "
                             "where fk is not null){filter}")

    # delete all not bookmarked pages with icons
    urls_where = f"where page_url not in ({bookmarked_urls_query.format(db='places.', filter='')})"
    cmds += __shred_sqlite_char_columns('moz_pages_w_icons',
                                        ('page_url',), urls_where, path)

    # delete all not bookmarked icons to pages mapping
    mapping_where = "where page_id not in (select id from moz_pages_w_icons)"
    cmds += __shred_sqlite_char_columns('moz_icons_to_pages',
                                        where=mapping_where, path=path)

    # This intermediate cleaning is needed for the next query to favicons
    # db which collects icon ids that don't have a bookmark or have domain
    # level bookmark.
    FileUtilities.execute_sqlite3(path, cmds)
    cmds = ""

    # Collect favicons that are not bookmarked with their full url,
    # which collects also domain level bookmarks.
    id_and_url_pairs = _get_sqlite_values(path,
                                          "select id, icon_url from moz_icons where "
                                          "(id not in (select icon_id from moz_icons_to_pages))")

    # We query twice the bookmarked urls and this is a kind of
    # duplication. This is because the first usage of bookmarks
    # is for refining further queries to favicons db and if we
    # first extract the bookmarks as a Python list and give them
    # to the query we need to pay attention to escaping JavaScript
    # strings in some bookmarks and probably other things. So the
    # safer way for now is to not compose a query with Python list
    # of extracted urls.

    def row_factory(_cursor, row):
        return row[0]
    # With the row_factory bookmarked_urls is a list of urls, instead
    # of list of tuples with first element a url
    bookmarked_urls = _get_sqlite_values(places_path,
                                         bookmarked_urls_query.format(
                                             db='', filter=" and url NOT LIKE 'javascript:%'"),
                                         row_factory)

    bookmarked_urls_domains = set(map(_remove_path_from_url, bookmarked_urls))
    # Delete orphaned favicons whose domain is not bookmarked.
    # Favicons for bookmarked domains are kept regardless of URL path
    # depth, because Firefox stores site favicons at deep paths (e.g.
    # https://example.com/media/img/favicon.ico) and deleting them causes
    # bookmark icons to revert to generic icons.
    # https://github.com/bleachbit/bleachbit/issues/1537
    ids_to_delete = [id for id, url in id_and_url_pairs
                     if _remove_path_from_url(url) not in bookmarked_urls_domains
                     ]

    # delete all not bookmarked icons
    if ids_to_delete:
        if not all(isinstance(i, int) for i in ids_to_delete):
            raise ValueError('icon IDs must be integers')
        ids_str = ','.join(str(i) for i in ids_to_delete)
        icons_where = f'where (id in ({ids_str}))'
        cols = ('icon_url', 'data')
        cmds += __shred_sqlite_char_columns('moz_icons',
                                            cols, icons_where, path)
        FileUtilities.execute_sqlite3(path, cmds)


def get_chrome_bookmark_ids(history_path):
    """Given the path of a history file, return the ids in the
    urls table that are bookmarks"""
    urls = set()
    # The second file holds the bookmarks saved in the Google account
    for name in ('Bookmarks', 'AccountBookmarks'):
        bookmark_path = os.path.join(os.path.dirname(history_path), name)
        if os.path.exists(bookmark_path):
            urls.update(get_chrome_bookmark_urls(bookmark_path))
    urls = list(urls)
    ids = []
    # Look up ids in batches. SQLite caps host parameters (default 999), so
    # chunk the URLs instead of opening a connection per bookmark.
    chunk_size = 500
    for i in range(0, len(urls), chunk_size):
        chunk = urls[i:i + chunk_size]
        placeholders = ','.join('?' * len(chunk))
        ids += get_sqlite_int(
            history_path,
            f'select id from urls where url in ({placeholders})',
            tuple(chunk))
    return ids


# A real bookmarks file is a few MiB
_BOOKMARKS_MAX_BYTES = 256 * 1024 * 1024


def get_chrome_bookmark_urls(path):
    """Return a list of bookmarked URLs in Google Chrome/Chromium"""
    # A plain open() waits for good on a pipe put in place of the file
    # pylint: disable-next=protected-access
    fd = FileUtilities._open_nofollow_fd(path, os.O_RDONLY)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or \
                info.st_size > _BOOKMARKS_MAX_BYTES:
            raise OSError(errno.EINVAL, 'not a bookmarks file', path)
        f = os.fdopen(fd, 'r', encoding='utf-8')
    except BaseException:
        os.close(fd)
        raise
    # read file to parser
    try:
        js = json.load(f)
    finally:
        f.close()

    # empty list
    urls = []

    # local recursive function
    def get_chrome_bookmark_urls_helper(node):
        if not isinstance(node, dict):
            return
        if 'type' not in node:
            return
        if node['type'] == "folder":
            # folders have children
            for child in node['children']:
                get_chrome_bookmark_urls_helper(child)
        if node['type'] == "url" and 'url' in node:
            urls.append(node['url'])

    # find bookmarks
    for node in js['roots'].values():
        get_chrome_bookmark_urls_helper(node)

    return list(set(urls))  # unique
