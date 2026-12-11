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
Check for updates via the Internet
"""

# standard library
import hashlib
import logging
import os
import re
import sys
import xml.dom.minidom

# local
import bleachbit
from bleachbit.General import reject_xml_dtd
from bleachbit.Language import get_text as _
from bleachbit.Network import (download_url_to_fn, fetch_url,
                               get_ip_for_url, get_update_request_headers,
                               RequestException, HAVE_REQUESTS)


logger = logging.getLogger(__name__)


def update_winapp2(url, hash_expected, append_text, cb_success):
    """Download latest winapp2.ini file.  Hash is sha512 or None to disable checks"""
    if not url.lower().startswith('https://'):
        logger.warning('refusing insecure winapp2 URL: %s', url)
        return
    # first, determine whether an update is necessary

    fn = os.path.join(bleachbit.personal_cleaners_dir, 'winapp2.ini')
    if os.path.exists(fn):
        with open(fn, 'rb') as f:
            hash_current = hashlib.sha512(f.read()).hexdigest()
            if not hash_expected or hash_current == hash_expected:
                # update is same as current
                return
    # download update
    # Define error handler to propagate download errors

    def on_error(msg, msg2):
        raise RuntimeError(f"{msg}: {msg2}")

    if download_url_to_fn(url, fn, hash_expected, on_error):
        # TRANSLATORS: Status message after a successful winapp2.ini update.
        append_text(_('New winapp2.ini was downloaded.'))
        cb_success()


def update_dialog(parent, updates):
    """Updates contains the version numbers and URLs"""
    # import these here to allow headless mode.
    from bleachbit.GtkShim import Gtk
    from bleachbit.GuiBasic import open_url
    dlg = Gtk.Dialog(
        # TRANSLATORS: Title of the software update dialog.
        title=_("Update BleachBit"),
        transient_for=parent,
        modal=True,
        destroy_with_parent=True)
    dlg.set_default_size(250, 125)

    # TRANSLATORS: Message in the software update dialog.
    label = Gtk.Label(label=_("A new version is available."))
    dlg.vbox.pack_start(label, True, True, 0)

    for (ver, url) in updates:
        box_update = Gtk.Box()
        # TRANSLATORS: %s expands to version such as '4.6.0'
        button_stable = Gtk.Button(_("Update to version %s") % ver)
        # Bind url now: the callback runs after the loop, when url would
        # otherwise be the last update's.
        button_stable.connect(
            'clicked', lambda dummy, url=url: open_url(url, parent, False))
        button_stable.connect('clicked', lambda dummy: dlg.response(0))
        box_update.pack_start(button_stable, False, True, 10)
        dlg.vbox.pack_start(box_update, False, True, 0)

    dlg.add_button(Gtk.STOCK_CLOSE, Gtk.ResponseType.CLOSE)

    dlg.show_all()
    dlg.run()
    dlg.destroy()

    return False


def check_updates(check_beta, check_winapp2, append_text, cb_success):
    """Check for updates via the Internet

    Returns a list of (ver, url) pairs, empty when the check succeeded
    and there is no update, or None when the check itself failed.
    """
    url = bleachbit.update_check_url
    if 'windowsapp' in sys.executable.lower():
        url += '?windowsapp=1'
    try:
        response = fetch_url(url,
                             headers=get_update_request_headers())
    except (RequestException, OSError) as e:
        logger.error(
            _('Error when opening a network connection to check for updates. Please verify the network is working and that a firewall is not blocking this application. Error message: {}').format(str(e)))
        logger.debug('URL %s has IP address %s', url, get_ip_for_url(url))
        if HAVE_REQUESTS and hasattr(e, 'response') and e.response is not None:
            logger.debug(e.response.headers)
        return None
    try:
        # pyexpat rejects a str carrying an encoding declaration; pass bytes
        reject_xml_dtd(response.content, 'update XML')
        dom = xml.dom.minidom.parseString(response.content)
    except Exception:
        logger.exception(
            'The update information does not parse: %s', response.text)
        return None

    def parse_updates(element):
        """Return a (ver, url) pair, or None when there is nothing usable"""
        if not element:
            return None
        ver = element[0].getAttribute('ver')
        child = element[0].firstChild
        url = child.data.strip() if child is not None and hasattr(child, 'data') else ''
        if not (isinstance(ver, str) and isinstance(url, str)
                and url.lower().startswith('https://')):
            logger.warning('ignoring malformed update entry: ver=%r, url=%r',
                           ver, url)
            return None
        return ver, url

    stable = parse_updates(dom.getElementsByTagName("stable"))
    beta = parse_updates(dom.getElementsByTagName("beta"))

    wa_element = dom.getElementsByTagName('winapp2')
    if check_winapp2 and wa_element:
        wa_sha512 = wa_element[0].getAttribute('sha512')
        wa_url = wa_element[0].getAttribute('url')
        if re.fullmatch(r'[0-9a-fA-F]{128}', wa_sha512):
            try:
                update_winapp2(wa_url, wa_sha512, append_text, cb_success)
            except Exception as e:
                logger.error('Failed to update winapp2.ini: %s', e)
        else:
            logger.warning(
                'ignoring winapp2 update without a SHA-512 hash: %s', wa_url)

    dom.unlink()

    if stable and beta and check_beta:
        return [stable, beta]
    if stable:
        return [stable]
    if beta and check_beta:
        return [beta]
    return []
