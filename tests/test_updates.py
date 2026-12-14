"""Update startup policy tests with the production module and fake external I/O.

Run: python3 -m unittest discover -s tests -v
"""
import base64
import errno
import importlib.util
import io
import itertools
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import types
import unittest
import urllib.parse
import urllib.request
from unittest.mock import Mock, patch
from xml.dom import minidom
from xml.parsers.expat import ExpatError


SOURCE = Path(__file__).resolve().parents[1] / 'src'


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, SOURCE / path)
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, {name: module}):
        spec.loader.exec_module(module)
    return module


xbmc = types.ModuleType('xbmc')
xbmc.Player = lambda: types.SimpleNamespace(isPlaying=lambda: False)
xbmcgui = types.ModuleType('xbmcgui')
xbmcgui.Dialog = lambda: types.SimpleNamespace(select=lambda *args: -1)
with patch.dict(sys.modules, {'xbmc': xbmc, 'xbmcgui': xbmcgui,
                             'oeWindows': types.ModuleType('oeWindows')}):
    MODULE = load_module('settings_updates', 'resources/lib/modules/updates.py')


CUSTOM_FEED = 'https://updates.invalid/custom.json'
CATALOG = {'CoreELEC-21.3': {
    'url': 'https://updates.invalid/',
    'prettyname_regex': r'21\.3',
    'project': {'Amlogic-ng.arm': {'releases': {
        '1': {'file': {'name': 'CoreELEC-Amlogic-ng.arm-21.3.tar'}}}}}}}


class FakeOE:
    LOGDEBUG, LOGINFO, LOGERROR = 0, 1, 3
    RPI_CPU_VER = '0'
    ARCHITECTURE = 'Amlogic-ng.arm'
    SYSTEMID = 'test'
    DISTRIBUTION = 'CoreELEC'
    VERSION = '21.3'
    VERSION_ID = '21.3'
    LAST_STABLE = None
    BUILDER_VERSION = None
    BUILDER_NAME = None

    def __init__(self, saved):
        self.saved = dict(saved)
        self.requests = []
        self.logs = []
        self.notifications = []
        self.dictModules = {}
        self.winOeMain = types.SimpleNamespace(build_menu=Mock())

    def dbg_log(self, *args):
        self.logs.append(args)

    def read_setting(self, group, key):
        assert group == 'updates'
        return self.saved.get(key)

    def write_setting(self, group, key, value):
        assert group == 'updates'
        self.saved[key] = value
        return True

    def load_url(self, url):
        self.requests.append(url)
        return json.dumps(CATALOG if url == CUSTOM_FEED else {'data': {}})

    def notify(self, *args):
        self.notifications.append(args)

    def _(self, number):
        return str(number)

    @staticmethod
    def url_quote(value):
        return value


class CapturedThread:
    def __init__(self, oe):
        self.oe = oe
        self.wait_evt = types.SimpleNamespace(set=Mock())
        self.start = Mock()
        self.stop = Mock()


class UpdatePolicyTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.worker_class = MODULE.updateThread
        self.patcher = patch.object(MODULE, 'updateThread', CapturedThread)
        self.patcher.start()
        self.addCleanup(self.patcher.stop)

    def create(self, saved=None):
        oe = FakeOE(saved or {})
        update = MODULE.updates(oe)
        update.LOCAL_UPDATE_DIR = self.directory.name
        update.UPDATE_DOWNLOAD_URL = 'https://%s/%s/%s'
        update.UPDATE_REQUEST_URL = 'https://updates.invalid/updates.php'
        update.get_hardware_flags = lambda: 'test'
        oe.dictModules['updates'] = update
        return update, oe

    def cycle(self, update, oe):
        worker = self.worker_class(oe)
        waits = []

        def wait(seconds):
            waits.append(seconds)
            worker.stopped = True

        worker.wait_evt = types.SimpleNamespace(wait=wait, clear=lambda: None)
        worker.run()
        return waits

    @staticmethod
    def item(name, value):
        values = {'category': 'update', 'entry': name, 'value': value}
        return types.SimpleNamespace(getProperty=values.__getitem__)

    def test_default_startup_and_background_do_not_request_updates(self):
        update, oe = self.create()
        update.start_service()
        settings = update.struct['update']['settings']
        self.assertEqual(settings['AutoUpdate']['value'], 'manual')
        self.assertEqual(settings['AutoUpdate']['values'][0], 'manual')
        for key in ('SubmitStats', 'UpdateNotify', 'ShowCustomChannels'):
            self.assertEqual(settings[key]['value'], '0')
        self.assertIsNone(update.update_json)
        self.assertEqual(self.cycle(update, oe), [21600])
        self.assertEqual(oe.requests, [])
        self.assertFalse(any(log[-1] == oe.LOGERROR for log in oe.logs))

    def test_all_saved_startup_combinations(self):
        for auto, notify, stats, custom in itertools.product(
                ('manual', 'auto'), ('0', '1'), ('0', '1'), ('0', '1')):
            with self.subTest(auto=auto, notify=notify, stats=stats, custom=custom):
                saved = {'AutoUpdate': auto, 'UpdateNotify': notify,
                         'SubmitStats': stats, 'ShowCustomChannels': custom,
                         'CustomChannel1': CUSTOM_FEED}
                update, oe = self.create(saved)
                update.start_service()
                enabled = auto == 'auto' or notify == '1'
                self.assertEqual(oe.requests, [CUSTOM_FEED] if enabled and custom == '1' else [])
                oe.requests.clear()
                self.cycle(update, oe)
                self.assertEqual(len(oe.requests), int(enabled))
                if enabled:
                    self.assertIn('updates.php?', oe.requests[0])
                    self.assertEqual('&nostats' in oe.requests[0], stats == '0')
                for key, value in saved.items():
                    self.assertEqual(update.struct['update']['settings'][key]['value'], value)

    def test_no_implicit_catalog_on_menu_reentry_or_manual_refresh(self):
        for saved in ({}, {'ShowCustomChannels': '1'},
                      {'ShowCustomChannels': '0', 'CustomChannel1': CUSTOM_FEED,
                       'Channel': 'CoreELEC-21.3'}):
            with self.subTest(saved=saved):
                update, oe = self.create(saved)
                update.start_service()
                update.load_menu(None)
                update.load_menu(None)
                update.do_manual_update()
                self.assertEqual(oe.requests, [])
                self.assertEqual(oe.winOeMain.build_menu.call_count, 2)
                self.assertEqual(update.get_channels(), [])
                self.assertEqual(update.get_available_builds(), [])
                self.assertEqual(oe.saved, saved)

    def test_manual_page_fetches_channels_on_demand_and_reuses_result(self):
        update, oe = self.create({'Channel': 'CoreELEC-21.3', 'ShowCustomChannels': '1',
                                  'CustomChannel1': CUSTOM_FEED})
        update.start_service()
        self.assertEqual(oe.requests, [])
        update.load_menu(None)
        self.assertEqual(len(oe.requests), 1)
        self.assertEqual(update.struct['update']['settings']['Channel']['values'], ['CoreELEC-21.3'])
        self.assertEqual(update.struct['update']['settings']['Build']['values'], ['21.3'])
        update.load_menu(None)
        self.assertEqual(len(oe.requests), 1)
        self.assertEqual(oe.winOeMain.build_menu.call_count, 2)
        self.cycle(update, oe)
        self.assertEqual(len(oe.requests), 1)

    def test_explicit_manual_update_refreshes_even_with_both_switches_off(self):
        update, oe = self.create({'Channel': 'CoreELEC-21.3', 'ShowCustomChannels': '1',
                                  'CustomChannel1': CUSTOM_FEED})
        update.start_service()
        update.load_menu(None)
        update.do_manual_update()
        self.assertEqual(oe.requests, [CUSTOM_FEED, CUSTOM_FEED])
        self.assertEqual(update.struct['update']['settings']['Build']['values'], ['21.3'])
        self.assertFalse(hasattr(update, 'update_in_progress'))

    def test_notification_toggle_wakes_worker_and_disabling_stops_requests(self):
        update, oe = self.create()
        update.start_service()
        self.assertEqual(update.struct['update']['settings']['UpdateNotify']['action'], 'set_auto_update')
        update.set_auto_update(self.item('UpdateNotify', '1'))
        update.update_thread.wait_evt.set.assert_called_once()
        self.cycle(update, oe)
        self.assertEqual(len(oe.requests), 1)
        update.set_auto_update(self.item('UpdateNotify', '0'))
        self.cycle(update, oe)
        self.assertEqual(len(oe.requests), 1)
        self.assertEqual(oe.saved['UpdateNotify'], '0')

    def test_auto_toggle_wakes_worker_and_preserves_notification_off(self):
        update, oe = self.create()
        update.start_service()
        update.set_auto_update(self.item('AutoUpdate', 'auto'))
        self.cycle(update, oe)
        self.assertEqual(len(oe.requests), 1)
        self.assertEqual(update.struct['update']['settings']['UpdateNotify']['value'], '0')
        update.set_auto_update(self.item('AutoUpdate', 'manual'))
        self.cycle(update, oe)
        self.assertEqual(len(oe.requests), 1)

    def test_explicit_forced_check_keeps_no_stats_flag(self):
        update, oe = self.create()
        update.start_service()
        update.check_updates_v2(force=True)
        self.assertEqual(len(oe.requests), 1)
        self.assertIn('&nostats', oe.requests[0])

    def test_pending_update_respects_notification_switch(self):
        for notify in ('0', '1'):
            with self.subTest(notify=notify):
                update, oe = self.create({'UpdateNotify': notify})
                update.start_service()
                oe.requests.clear()
                update.update_in_progress = True
                self.assertEqual(self.cycle(update, oe), [3600])
                self.assertEqual(len(oe.notifications), int(notify))
                self.assertEqual(oe.requests, [])

    def test_failed_manual_catalog_is_retried_when_page_is_reopened(self):
        update, oe = self.create({'ShowCustomChannels': '1', 'CustomChannel1': CUSTOM_FEED})
        update.start_service()
        with patch.object(update, 'get_json', side_effect=[None, CATALOG]) as fetch:
            update.load_menu(None)
            self.assertIsNone(update.update_json)
            update.load_menu(None)
            self.assertEqual(update.update_json, CATALOG)
            self.assertEqual(fetch.call_count, 2)

    def test_explicit_custom_channel_refresh_is_not_an_automatic_check(self):
        update, oe = self.create()
        update.start_service()
        update.set_custom_channel(self.item('ShowCustomChannels', '1'))
        self.assertEqual(oe.requests, [])
        update.set_custom_channel(self.item('CustomChannel1', CUSTOM_FEED))
        self.assertEqual(oe.requests, [CUSTOM_FEED])
        self.assertFalse(update.automatic_checks_enabled())

    def test_chinese_channel_names_and_offline_custom_channel_catalog(self):
        first = 'https://updates.invalid/固件/releases.json'
        second = 'https://updates.invalid/损坏/releases.json'
        update, oe = self.create({
            'ShowCustomChannels': '1',
            'CustomChannel1': first,
            'CustomChannel2': second,
            'CustomChannel3': CUSTOM_FEED,
            'Channel': 'CoreELEC-中文',
        })
        custom = {
            'CoreELEC-中文': CATALOG['CoreELEC-21.3'],
            '测试通道': CATALOG['CoreELEC-21.3'],
            'CoreELEC-21.3': {
                **CATALOG['CoreELEC-21.3'],
                'project': {'Amlogic-ng.arm': {'releases': {'1': None}}},
            },
        }
        replies = {
            CUSTOM_FEED: iter([None, json.dumps(CATALOG)]),
            first: iter([json.dumps(custom)]),
            second: iter(['["invalid catalog"]', '{}']),
        }

        def load_url(url):
            oe.requests.append(url)
            return next(replies[url])

        oe.load_url = load_url
        update.load_values()
        settings = update.struct['update']['settings']
        update.load_menu(None)
        self.assertFalse(update.update_json_complete)
        self.assertEqual(settings['Channel']['values'], ['CoreELEC-中文', '测试通道'])
        self.assertEqual(settings['Build']['values'], ['21.3'])

        update.load_menu(None)
        self.assertTrue(update.update_json_complete)
        self.assertEqual(settings['Channel']['values'], ['CoreELEC-21.3', 'CoreELEC-中文', '测试通道'])
        self.assertEqual(settings['Build']['values'], ['21.3'])
        self.assertEqual(oe.requests, [first, second, CUSTOM_FEED, second, CUSTOM_FEED])

    def test_failed_custom_refresh_preserves_selected_channel_and_hides_credentials(self):
        url = 'https://user:secret@updates.invalid/releases.json?token=private'
        update, oe = self.create({'ShowCustomChannels': '1', 'CustomChannel1': url, 'Channel': '中文'})
        update.load_values()
        update.set_custom_channel()
        self.assertEqual(update.struct['update']['settings']['Channel']['value'], '中文')
        self.assertEqual(oe.saved['Channel'], '中文')
        dialog = Mock()
        with patch.object(xbmcgui, 'Dialog', return_value=dialog):
            update.build_json(notify_error=True)
        message = dialog.ok.call_args.args[1]
        self.assertIn('32017', message)
        self.assertNotIn('secret', message)
        self.assertNotIn('private', message)

    def test_custom_sort_train_strict_weak_ordering_across_permutations(self):
        update, _ = self.create()
        expected = [
            'CoreELEC-21.10', 'CoreELEC-21.3.1', 'CoreELEC-21.3', 'CoreELEC-21.2',
            'CoreELEC-inf', 'CoreELEC-nan', 'CoreELEC-中文',
        ]
        for names in itertools.permutations(expected):
            update.update_json = dict.fromkeys(names)
            self.assertEqual(update.get_channels(), expected)


class SettingsIOTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.kodi_log = Mock()
        kodi = types.SimpleNamespace(
            LOGDEBUG=0, LOGINFO=1, LOGWARNING=2, LOGERROR=3,
            log=self.kodi_log, Monitor=lambda: types.SimpleNamespace(abortRequested=lambda: False),
        )
        self.gui = types.SimpleNamespace(WindowXMLDialog=object, Dialog=Mock(), ListItem=self.list_item)
        addon = types.SimpleNamespace(getAddonInfo=lambda key: str(SOURCE), getLocalizedString=str)
        stubs = {
            'xbmc': kodi,
            'xbmcgui': self.gui,
            'xbmcaddon': types.SimpleNamespace(Addon=lambda **kwargs: addon),
            'xbmcvfs': types.SimpleNamespace(translatePath=lambda path: path),
            'defaults': types.ModuleType('defaults'),
            'dbus_utils': types.ModuleType('dbus_utils'),
        }
        real_open = open
        real_getsize = os.path.getsize

        def open_fixture(file, *args, **kwargs):
            if file == '/etc/os-release':
                return io.StringIO('NAME=CoreELEC\nVERSION=21.3\nCOREELEC_ARCH=Amlogic-ng.arm\n')
            return real_open(file, *args, **kwargs)

        self.addCleanup(setattr, minidom.Element, 'writexml', minidom.Element.writexml)
        with patch.dict(sys.modules, stubs):
            windows = load_module('oeWindows', 'resources/lib/oeWindows.py')
            with (
                patch.dict(sys.modules, {'oeWindows': windows}),
                patch.dict(os.environ, {'XBMC_USER_HOME': str(self.directory), 'CONFIG_CACHE': str(self.directory / 'cache')}),
                patch.object(sys, 'path', sys.path.copy()),
                patch('builtins.open', side_effect=open_fixture),
                patch.object(os.path, 'getsize', side_effect=lambda path: 0 if path == '/etc/release-notes' else real_getsize(path)),
            ):
                self.oe = load_module('settings_oe', 'oe.py')
        self.config = Path(self.oe.configFile)

    @staticmethod
    def list_item(label=''):
        properties = {}
        return types.SimpleNamespace(
            label=label, setProperty=properties.__setitem__, getProperty=lambda key: properties.get(key, ''),
        )

    def test_read_declared_xml_encoding_and_rewrite_as_utf8(self):
        for encoding, name in (('utf-16', '测试通道'), ('iso-8859-1', 'Ã©')):
            with self.subTest(encoding=encoding):
                xml = ('<?xml version="1.0" encoding="%s"?><coreelec note="&quot; &amp;">'
                       '<settings><updates><Channel>%s</Channel></updates></settings></coreelec>') % (encoding, name)
                self.config.write_bytes(xml.encode(encoding))
                self.assertEqual(self.oe.read_setting('updates', 'Channel'), name)
                self.oe.write_setting('updates', 'CustomChannel2', '/storage/固件更新?a=1&b=2')
                self.assertEqual(self.oe.read_setting('updates', 'Channel'), name)
                self.assertEqual(self.oe.read_setting('updates', 'CustomChannel2'), '/storage/固件更新?a=1&b=2')
                self.assertEqual(minidom.parseString(self.config.read_bytes()).documentElement.getAttribute('note'), '" &')

    def test_failed_sync_or_replace_preserves_settings_and_unlocks(self):
        self.oe.write_setting('updates', 'Channel', '原通道')
        before = self.config.read_bytes()
        for operation in ('fsync', 'replace'):
            with self.subTest(operation=operation), patch.object(os, operation, side_effect=OSError(errno.ENOSPC, 'disk full')):
                self.oe.write_setting('updates', 'Channel', '新通道')
                self.assertEqual(self.config.read_bytes(), before)
                self.assertEqual(list(self.config.parent.iterdir()), [self.config])
        self.oe.write_setting('updates', 'Channel', 'invalid\x00')
        self.assertEqual(self.config.read_bytes(), before)
        corrupt = b'<coreelec><broken>'
        self.config.write_bytes(corrupt)
        self.assertEqual(self.oe.read_setting('updates', 'Channel', 'default'), 'default')
        self.assertFalse(self.oe.write_setting('updates', 'Channel', '新通道'))
        self.assertEqual(self.config.read_bytes(), corrupt)
        self.config.write_bytes(before)
        self.oe.write_setting('updates', 'Channel', '恢复通道')
        self.assertEqual(self.oe.read_setting('updates', 'Channel'), '恢复通道')

    def test_overlapping_writes_keep_both_values(self):
        first_read = threading.Event()
        allow_save = threading.Event()
        second_started = threading.Event()
        second_read = threading.Event()
        load_config = self.oe.load_config

        def load_snapshot():
            snapshot = load_config()
            if threading.current_thread() is first:
                first_read.set()
                if not allow_save.wait(3):
                    raise RuntimeError('timed out waiting to write first setting')
            else:
                second_read.set()
            return snapshot

        def write_second():
            second_started.set()
            self.oe.write_setting('updates', 'CustomChannel3', '/storage/备用通道')

        first = threading.Thread(target=self.oe.write_setting, args=('updates', 'CustomChannel2', '/storage/固件'), daemon=True)
        second = threading.Thread(target=write_second, daemon=True)
        with patch.object(self.oe, 'load_config', side_effect=load_snapshot):
            first.start()
            try:
                self.assertTrue(first_read.wait(3))
                second.start()
                self.assertTrue(second_started.wait(3))
                self.assertFalse(second_read.wait(0.1))
            finally:
                allow_save.set()
                first.join(3)
                if second.ident is not None:
                    second.join(3)
        self.assertFalse(first.is_alive())
        self.assertFalse(second.is_alive())
        self.assertEqual(self.oe.read_setting('updates', 'CustomChannel2'), '/storage/固件')
        self.assertEqual(self.oe.read_setting('updates', 'CustomChannel3'), '/storage/备用通道')

    def test_legacy_migration_validates_before_publishing_and_can_retry(self):
        target = self.directory / 'active' / 'oe_settings.xml'
        legacy = self.directory / 'legacy'
        legacy.mkdir()
        settings = legacy / 'oe_settings.xml'
        settings.write_bytes(b'<libreelec>')
        with self.assertRaises(ExpatError):
            self.oe._migrate_settings(target, legacy)
        self.assertFalse(target.parent.exists())
        self.assertEqual(list(self.directory.glob('.oe-migrate-*')), [])

        xml = ('<?xml version="1.0" encoding="UTF-16"?><libreelec name="中文">'
               '<settings><libreelec><wizard_completed>True</wizard_completed></libreelec>'
               '<updates><Channel>中文<![CDATA[通道]]></Channel></updates></settings></libreelec>').encode('utf-16')
        settings.write_bytes(xml)
        (legacy / 'readme').write_bytes(b'other addon data')
        self.oe._migrate_settings(target, legacy)
        self.oe.configFile = str(target)
        converted = minidom.parseString(target.read_bytes())
        self.assertEqual(converted.documentElement.tagName, 'coreelec')
        self.assertEqual(converted.documentElement.getAttribute('name'), '中文')
        self.assertEqual(self.oe.read_setting('coreelec', 'wizard_completed'), 'True')
        self.assertEqual(self.oe.read_setting('updates', 'Channel'), '中文通道')
        self.assertEqual((target.parent / 'readme').read_bytes(), b'other addon data')
        self.assertEqual(settings.read_bytes(), xml)

    def test_url_quoting_authentication_and_redaction(self):
        url = 'https://user:%40密码@例子.invalid:8443/固件/a%2fb %FF?q=a%26b%3Dc%2Bd&token=private'
        response = io.BytesIO('{"中文":{}}'.encode('utf-8-sig'))
        opener = Mock()
        opener.open.return_value = response
        with patch.object(urllib.request, 'build_opener', return_value=opener) as build_opener:
            self.assertEqual(self.oe.load_url(url), '{"中文":{}}')
        self.assertTrue(response.closed)
        request = opener.open.call_args.args[0]
        self.assertEqual(request.host, 'xn--fsqu00a.invalid:8443')
        self.assertEqual(request.selector, '/%E5%9B%BA%E4%BB%B6/a%2fb%20%FF?q=a%26b%3Dc%2Bd&token=private')
        authentication = request.get_header('Authorization').removeprefix('Basic ')
        self.assertEqual(base64.b64decode(authentication), 'user:@密码'.encode('utf-8'))
        handler = build_opener.call_args.args[0]
        same_origin = handler.redirect_request(request, None, 302, 'Found', {}, 'https://xn--fsqu00a.invalid:8443/other')
        self.assertEqual(same_origin.get_header('Authorization'), request.get_header('Authorization'))
        for location in ('https://other.invalid/', 'http://xn--fsqu00a.invalid:8443/', 'https://xn--fsqu00a.invalid:443/'):
            redirect = handler.redirect_request(request, None, 302, 'Found', {}, location)
            self.assertIsNone(redirect.get_header('Authorization'))

        for source in (url, 'https://user:secret@[invalid/release'):
            opener.open.side_effect = OSError(source)
            with patch.object(urllib.request, 'build_opener', return_value=opener):
                self.assertIsNone(self.oe.load_url(source))
        log = '\n'.join(call.args[0] for call in self.kodi_log.call_args_list)
        self.assertIn('***@xn--fsqu00a.invalid:8443', log)
        self.assertNotIn('密码', log)
        self.assertNotIn('private', log)
        self.assertNotIn('secret', log)

        ipv6, _ = self.oe._prepare_url_request('http://[::1]:8080/releases 100%.json?#fragment')
        self.assertEqual(ipv6.full_url, 'http://[::1]:8080/releases%20100%25.json?')

    def test_local_file_paths_preserve_bytes_and_require_local_authority(self):
        path = str(self.directory / '我的资源 100%?.json')
        with open(path.encode('utf-8'), 'wb') as catalog:
            catalog.write('{"本地通道":{}}'.encode('utf-8'))
        self.assertEqual(self.oe.load_url(path), '{"本地通道":{}}')
        quoted = urllib.parse.quote(path)
        self.assertEqual(self.oe.load_url('file://localhost' + quoted), '{"本地通道":{}}')
        self.assertIsNone(self.oe.load_url('file://elsewhere.invalid' + quoted))

        raw_path = os.fsencode(self.directory) + b'/catalog-\xff.json'
        with open(raw_path, 'wb') as catalog:
            catalog.write(b'{}')
        self.assertEqual(self.oe.load_url('file://' + urllib.parse.quote_from_bytes(raw_path)), '{}')
        os.unlink(raw_path)
        os.unlink(path.encode('utf-8'))

    def test_download_accepts_unknown_length_and_preserves_destination_on_short_read(self):
        destination = self.directory / 'archive'
        url = 'https://updates.invalid/固件/a%2fb.tar?token=a%2Bb'
        complete = io.BytesIO(b'archive data')
        complete.headers = {}
        with patch.object(urllib.request, 'urlopen', return_value=complete) as transport:
            self.assertEqual(self.oe.download_file(url, destination, silent=True), destination)
        self.assertEqual(transport.call_args.args[0].selector, '/%E5%9B%BA%E4%BB%B6/a%2fb.tar?token=a%2Bb')
        self.assertTrue(complete.closed)
        self.assertEqual(destination.read_bytes(), b'archive data')

        incomplete = io.BytesIO(b'short')
        incomplete.headers = {'Content-Length': '20'}
        with patch.object(urllib.request, 'urlopen', return_value=incomplete):
            self.assertIsNone(self.oe.download_file(url, destination, silent=True))
        self.assertTrue(incomplete.closed)
        self.assertEqual(destination.read_bytes(), b'archive data')
        unsynced = io.BytesIO(b'replacement')
        unsynced.headers = {}
        with patch.object(urllib.request, 'urlopen', return_value=unsynced), patch.object(os, 'fsync', side_effect=OSError(errno.ENOSPC, 'disk full')):
            self.assertIsNone(self.oe.download_file(url, destination, silent=True))
        self.assertTrue(unsynced.closed)
        self.assertEqual(destination.read_bytes(), b'archive data')
        self.assertEqual(list(self.directory.glob('.download-*')), [])

    def test_stage_chinese_images_and_clear_state_on_failed_download(self):
        update = MODULE.updates(self.oe)
        directory = self.directory / 'updates'
        update.LOCAL_UPDATE_DIR = str(directory)
        path = str(self.directory / '镜像.img.gz')
        with open(path.encode('utf-8'), 'wb') as image:
            image.write(b'archive data')
        update.update_file = 'file://' + urllib.parse.quote(path) + '?token=private#fragment'
        update.update_in_progress = True
        with patch.object(MODULE.subprocess, 'call'), patch.object(xbmcgui, 'Dialog', return_value=Mock(yesno=Mock(return_value=False))):
            update.do_autoupdate(silent=True)
        staged, = directory.iterdir()
        self.assertTrue(staged.name.isascii())
        self.assertTrue(staged.name.endswith('.img.gz'))
        self.assertEqual(staged.read_bytes(), b'archive data')
        self.assertTrue(update.update_in_progress)

        os.unlink(path.encode('utf-8'))
        update.update_file = path
        update.do_autoupdate(silent=True)
        self.assertFalse(hasattr(update, 'update_in_progress'))
        self.assertEqual(list(directory.iterdir()), [staged])

    def test_select_chinese_channel_and_resolve_exact_build(self):
        channel_name = '中文###自定义~~~通道'
        catalog = {channel_name: {
            'url': 'https://updates.invalid/固件/',
            'prettyname_regex': r'(21\.\d+)',
            'project': {'Amlogic-ng.arm': {'releases': {
                '3': None,
                '2': {'file': {'name': 'CoreELEC-21.4.tar'}},
                '1': {'file': {'name': 'CoreELEC-21.3.tar'}},
            }}},
        }}
        path = str(self.directory / '本地通道.json')
        with open(path.encode('utf-8'), 'w', encoding='utf-8') as catalog_file:
            json.dump(catalog, catalog_file, ensure_ascii=False)
        self.oe.write_setting('updates', 'CustomChannel1', path)
        self.oe.write_setting('updates', 'ShowCustomChannels', '1')
        update = MODULE.updates(self.oe)
        update.LOCAL_UPDATE_DIR = str(self.directory)
        update.UPDATE_DOWNLOAD_URL = 'https://%s/%s/%s'
        update.get_hardware_flags = lambda: 'test'
        self.oe.dictModules['updates'] = update
        update.load_values()

        window = self.oe.winOeMain
        items = []
        menu_item = self.list_item()
        menu_item.setProperty('modul', 'updates')
        config = Mock()
        config.reset.side_effect = items.clear
        config.addItem.side_effect = items.append
        config.getSelectedItem.side_effect = lambda: next(item for item in items if item.getProperty('entry') == 'Channel')
        window.getControl = lambda control_id: config if control_id == window.guiList else Mock(getSelectedItem=Mock(return_value=menu_item))
        window.emptyButtonLabels = Mock()
        window.onFocus = Mock()
        window.setFocusId = Mock()

        with patch.object(urllib.request, 'urlopen', side_effect=TimeoutError):
            update.load_menu(None)
        dialog = self.gui.Dialog.return_value
        dialog.select.return_value = -1
        window.onClick(window.guiList)
        self.assertIsNone(self.oe.read_setting('updates', 'Channel'))
        dialog.select.assert_called_with('32015', [channel_name])

        dialog.select.return_value = 0
        with patch.object(os, 'fsync', side_effect=OSError(errno.ENOSPC, 'disk full')):
            window.onClick(window.guiList)
        self.assertEqual(update.struct['update']['settings']['Channel']['value'], '')
        self.assertIsNone(self.oe.read_setting('updates', 'Channel'))
        window.onClick(window.guiList)
        self.assertEqual(self.oe.read_setting('updates', 'Channel'), channel_name)
        update.load_values()
        self.assertEqual(update.get_available_builds(), ['21.4', '21.3'])
        self.assertEqual(update.get_available_builds('21.4'), 'CoreELEC-21.4.tar')
        self.assertIsNone(update.get_available_builds('missing'))
        manual_dialog = Mock(select=Mock(return_value=0), yesno=Mock(return_value=True), ok=Mock(return_value=True))
        with (
            patch.object(urllib.request, 'urlopen', side_effect=TimeoutError),
            patch.object(xbmcgui, 'Dialog', return_value=manual_dialog),
            patch.object(update, 'do_autoupdate') as stage,
        ):
            update.do_manual_update()
        stage.assert_called_once_with()
        self.assertEqual(update.update_file, 'https://updates.invalid/固件/CoreELEC-21.4.tar')

        update.struct['update']['settings']['Channel']['values'] = None
        window.build_menu(update.struct)
        dialog.select.reset_mock()
        window.onClick(window.guiList)
        dialog.select.assert_not_called()
        self.assertEqual(self.oe.read_setting('updates', 'Channel'), channel_name)
        os.unlink(path.encode('utf-8'))


if __name__ == '__main__':
    unittest.main(verbosity=2)
