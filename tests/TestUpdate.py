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
Test case for module Update
"""


# standard imports
import http.client
import os
import os.path
from unittest.mock import Mock, patch
import xml.dom.minidom

# first party imports
from tests import common
import bleachbit
from bleachbit import logger, personal_cleaners_dir
from bleachbit.Network import fetch_url, RequestException
from bleachbit.Update import check_updates, update_winapp2


class UpdateTestCase(common.BleachbitTestCase):
    """Test case for module Update"""

    def test_check_updates_mock(self):
        """Unit test for function check_updates() using mock"""
        wa = '<winapp2 url="http://katana.oooninja.com/bleachbit/winapp2.ini" sha512="ce9e18252f608c8aff28811e372124d29a86404f328d3cd51f1f220578744bb8b15f55549eabfe8f1a80657fc940f6d6deece28e0532b3b0901a4c74110f7ba7"/>'
        update_tests = [
            ('<updates><stable ver="0.8.4">https://084</stable><beta ver="0.8.5beta">https://085beta</beta>%s</updates>' % wa,
             [('0.8.4', 'https://084'), ('0.8.5beta', 'https://085beta')]),
            ('<updates><stable ver="0.8.4">https://084</stable>%s</updates>' % wa,
             [('0.8.4', 'https://084')]),
            ('<updates><beta ver="0.8.5beta">https://085beta</beta>%s</updates>' % wa,
             [('0.8.5beta', 'https://085beta')]),
            ('<updates></updates>', [])]

        with patch('bleachbit.Update.fetch_url') as mock_fetch:
            # Configure mock responses
            mock_response = Mock()
            mock_response.status_code = 200
            mock_response.content = b''

            for xml_text, expected in update_tests:
                # Set up mock response content
                mock_response.text = xml_text
                mock_response.content = xml_text.encode()
                mock_fetch.return_value = mock_response

                # Run test
                updates = check_updates(True, False, None, None)
                self.assertEqual(updates, expected)

                # check_updates() must send update-specific headers
                mock_fetch.assert_called()
                _, fetch_kwargs = mock_fetch.call_args
                sent_headers = fetch_kwargs['headers']
                self.assertIn('X-BleachBit-Version', sent_headers)
                self.assertIn('X-OS-Type', sent_headers)
                self.assertIn('X-OS-Version', sent_headers)
                self.assertIn('X-Locale', sent_headers)
                if 'X-GTK-Version' in sent_headers:
                    self.assertIsInstance(sent_headers['X-GTK-Version'], str)

    def test_check_updates_rejects_dtd(self):
        """Update XML that declares a DTD is rejected"""
        xml_text = ('<?xml version="1.0"?><!DOCTYPE u [<!ENTITY x "y">]>'
                    '<updates><stable ver="1">http://x</stable></updates>')
        with patch('bleachbit.Update.fetch_url') as mock_fetch:
            resp = Mock()
            resp.status_code = 200
            resp.text = xml_text
            resp.content = xml_text.encode()
            mock_fetch.return_value = resp
            self.assertIsNone(check_updates(True, False, None, None))

    def test_check_updates_winapp2_requires_hash(self):
        """A winapp2 update without a full SHA-512 hash is ignored"""
        good = 'a' * 128
        for sha512, expected in (('', False), ('abc', False),
                                 ('g' * 128, False), (good, True)):
            xml_text = (f'<updates><winapp2 url="https://x/winapp2.ini" '
                        f'sha512="{sha512}"/></updates>')
            with self.subTest(sha512=sha512), \
                    patch('bleachbit.Update.fetch_url') as mock_fetch, \
                    patch('bleachbit.Update.update_winapp2') as mock_update:
                resp = Mock()
                resp.status_code = 200
                resp.text = xml_text
                resp.content = xml_text.encode()
                mock_fetch.return_value = resp
                self.assertEqual(check_updates(False, True, None, None), [])
                if expected:
                    mock_update.assert_called_once_with(
                        'https://x/winapp2.ini', good, None, None)
                else:
                    mock_update.assert_not_called()

    def test_check_updates_encoding_declaration(self):
        """Update XML with an encoding declaration still parses"""
        xml_text = ('<?xml version="1.0" encoding="UTF-8"?>'
                    '<updates><stable ver="9.9">https://999</stable></updates>')
        with patch('bleachbit.Update.fetch_url') as mock_fetch:
            resp = Mock()
            resp.status_code = 200
            resp.text = xml_text
            resp.content = xml_text.encode()
            mock_fetch.return_value = resp
            self.assertEqual(check_updates(True, False, None, None),
                             [('9.9', 'https://999')])

    def test_check_updates_rejects_insecure_url(self):
        """A stable/beta update URL that is not https is ignored"""
        xml_text = ('<updates><stable ver="1">http://insecure.example</stable>'
                    '<beta ver="2">https://secure.example</beta></updates>')
        with patch('bleachbit.Update.fetch_url') as mock_fetch:
            resp = Mock()
            resp.status_code = 200
            resp.text = xml_text
            resp.content = xml_text.encode()
            mock_fetch.return_value = resp
            updates = check_updates(True, False, None, None)
            self.assertEqual(updates, [('2', 'https://secure.example')])

    def test_check_updates_winapp2_download_fails(self):
        """A failed winapp2.ini download still returns the update"""
        xml_text = ('<updates><stable ver="9.9">https://999</stable>'
                    '<winapp2 url="https://example.invalid/winapp2.ini" '
                    f'sha512="{"a" * 128}"/></updates>')
        with patch('bleachbit.Update.fetch_url') as mock_fetch, \
                patch('bleachbit.Network.fetch_url',
                      return_value=Mock(status_code=503)):
            resp = Mock()
            resp.status_code = 200
            resp.text = xml_text
            resp.content = xml_text.encode()
            mock_fetch.return_value = resp
            self.assertEqual(check_updates(True, True, print, None),
                             [('9.9', 'https://999')])

    def test_check_updates_oserror(self):
        """An OSError from fetch_url (e.g. missing CA bundle) returns None"""
        with patch('bleachbit.Update.fetch_url',
                   side_effect=OSError('Could not find a suitable TLS CA certificate bundle')):
            self.assertIsNone(check_updates(True, True, print, None))

    # Keep the retries but skip the backoff waits between them
    @patch('urllib3.util.retry.Retry.sleep')
    def test_check_updates_bad_url(self, _mock_sleep):
        """check_updates() returns None on a server error or refused connection"""
        self.addCleanup(setattr, bleachbit, 'update_check_url',
                        bleachbit.update_check_url)
        with common.status_server() as url:
            bleachbit.update_check_url = url.format(500)
            self.assertIsNone(check_updates(True, False, None, None))
            # Refuse at the socket, so the rest of the stack still runs;
            # Windows is slow to refuse a real localhost connection
            with patch('urllib3.util.connection.create_connection',
                       side_effect=ConnectionRefusedError) as mock_connect:
                self.assertIsNone(check_updates(True, False, None, None))
            mock_connect.assert_called()

    def test_update_url(self):
        """Check that the real update URL returns XML"""
        try:
            response = fetch_url(bleachbit.update_check_url)
        except RequestException as e:
            self.skipTest(f'real network unavailable: {e}')
        else:
            self.assertEqual(response.status_code, 200)
            self.assertTrue(response.text.startswith('<?xml version='))
            xml.dom.minidom.parseString(response.text)

    def test_update_winapp2(self):
        fn = os.path.join(personal_cleaners_dir, 'winapp2.ini')
        if os.path.exists(fn):
            logger.info('deleting %s', fn)
            os.unlink(fn)
        self.addCleanup(lambda: os.path.exists(fn) and os.remove(fn))

        url = 'https://download.bleachbit.org/winapp2/winapp2-2021-11-22.ini'

        def expect_failure():
            raise AssertionError('Call should have failed')

        def on_success():
            succeeded['r'] = True

        succeeded = {'r': False}  # scope

        # bad hash
        self.assertRaises(RuntimeError, update_winapp2, url,
                          "notahash", print, expect_failure)

        # blank hash, download file
        try:
            update_winapp2(url, None, print, on_success)
        except RuntimeError as e:
            self.skipTest(f'real network unavailable: {e}')
        self.assertTrue(succeeded['r'])

        # blank hash, do not download again
        update_winapp2(url, None, print, on_success)
        update_winapp2(url, None, print, expect_failure)

    def test_update_winapp2_insecure_url_rejected(self):
        """An insecure winapp2 URL is refused before download, even with a hash"""
        with patch('bleachbit.Update.download_url_to_fn') as mock_dl:
            update_winapp2('http://example.invalid/winapp2.ini', None,
                           print, print)
            update_winapp2('http://example.invalid/winapp2.ini', 'a' * 128,
                           print, print)
            mock_dl.assert_not_called()

    def test_environment(self):
        """Check the sanity of the environment"""
        self.assertTrue(hasattr(http.client, 'HTTPSConnection'))
