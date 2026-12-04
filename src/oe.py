# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (C) 2009-2013 Stephan Raue (stephan@openelec.tv)
# Copyright (C) 2013 Lutz Fiebach (lufie@openelec.tv)
# Copyright (C) 2019-present Team LibreELEC (https://libreelec.tv)
# Copyright (C) 2020-present Team CoreELEC (https://coreelec.org)

################################# variables ##################################

import xbmc
import xbmcaddon
import xbmcgui
import xbmcvfs
import os
import re
import sys
import urllib.request, urllib.error, urllib.parse
import time
import threading
import tarfile
import traceback
import subprocess
import defaults
import shutil
import hashlib, binascii
import json
import tempfile

from xml.dom import minidom
from xml.sax.saxutils import quoteattr
from xbmc import LOGDEBUG, LOGINFO, LOGWARNING, LOGERROR
import xml.etree.ElementTree as ET

__author__ = 'CoreELEC'
__scriptid__ = 'service.coreelec.settings'
__addon__ = xbmcaddon.Addon(id=__scriptid__)
__cwd__ = __addon__.getAddonInfo('path')
__oe__ = sys.modules[globals()['__name__']]
__media__ = '%s/resources/skins/Default/media' % __cwd__
xbmcDialog = xbmcgui.Dialog()

xbmcm = xbmc.Monitor()

is_service = False
conf_lock = threading.RLock()
gui_lock = threading.RLock()
__busy__ = 0
xbmcIsPlaying = 0
input_request = False
dictModules = {}
listObject = {
    'list': 1100,
    'netlist': 1200,
    'btlist': 1300,
    'other': 1900,
    'test': 900,
    }
CANCEL = (
    9,
    10,
    216,
    247,
    257,
    275,
    61467,
    92,
    61448,
    )

dbusSystemBus = None

###############################################################################
########################## initialize module ##################################
## append resource subfolders to path

sys.path.append(xbmcvfs.translatePath(os.path.join(__cwd__, 'resources', 'lib')))
sys.path.append(xbmcvfs.translatePath(os.path.join(__cwd__, 'resources', 'lib', 'modules')))

## load oeSettings modules

import dbus_utils
import oeWindows
xbmc.log('## CoreELEC Addon ## ' + str(__addon__.getAddonInfo('version')))

class PINStorage:
    def __init__(self, module='system', prefix='pinlock', maxAttempts=4, delay=300):
        self.module = module
        self.prefix = prefix
        self.maxAttempts = maxAttempts
        self.delay = delay

        self.now = 0.0

        self.enabled = self.read('enable')
        self.salthash = self.read('pin')
        self.numFail = self.read('numFail')
        self.timeFail = self.read('timeFail')

        self.enabled = '0' if (self.enabled is None or self.enabled != '1') else '1'
        self.salthash = None if (self.salthash is None or self.salthash == '') else self.salthash
        self.numFail = 0 if (self.numFail is None or int(self.numFail) < 0) else int(self.numFail)
        self.timeFail = 0.0 if (self.timeFail is None or float(self.timeFail) <= 0.0) else float(self.timeFail)

        # Remove impossible configurations - if enabled we must have a valid hash, and vice versa.
        if self.isEnabled() != self.isSet():
            self.disable()

    def read(self, item):
        value = read_setting(self.module, '%s_%s' % (self.prefix, item))
        return None if value == '' else value

    def write(self, item, value):
        return write_setting(self.module, '%s_%s' % (self.prefix, item), str(value) if value else '')

    def isEnabled(self):
        return self.enabled == '1'

    def isSet(self):
        return self.salthash is not None

    def enable(self):
        if not self.isEnabled():
            self.enabled = '1'
            self.write('enable', self.enabled)

    def disable(self):
        if self.isEnabled():
            self.enabled = '0'
            self.write('enable', self.enabled)
        self.set(None)

    def set(self, value):
        oldSaltHash = self.salthash

        if value:
            salt = hashlib.sha256(os.urandom(60)).hexdigest().encode('ascii')
            newhash = hashlib.pbkdf2_hmac('sha512', value.encode('utf-8'), salt, 100000)
            newhash = binascii.hexlify(newhash)
            self.salthash = (salt + newhash).decode('ascii')
        else:
            self.salthash = None

        if self.salthash != oldSaltHash:
            self.write('pin', self.salthash)

    def verify(self, value):
        salt = self.salthash[:64].encode('ascii')
        oldhash = self.salthash[64:]
        newhash = hashlib.pbkdf2_hmac('sha512', value.encode('utf-8'), salt, 100000)
        newhash = binascii.hexlify(newhash).decode('ascii')
        return oldhash == newhash

    def fail(self):
        self.numFail += 1
        self.timeFail = time.time()
        self.write('numFail', self.numFail)
        self.write('timeFail', self.timeFail)

    def success(self):
        if self.numFail != 0 or self.timeFail != 0.0:
            self.numFail = 0
            self.timeFail = 0.0
            self.write('numFail', self.numFail)
            self.write('timeFail', self.timeFail)

    def isDelayed(self):
        self.now = time.time()

        if self.attemptsRemaining() > 0:
            return False

        if self.delayRemaining() > 0.0:
            return True

        self.success()
        return False

    def delayRemaining(self):
        elapsed = self.now - self.timeFail
        return (self.delay - elapsed) if elapsed < self.delay else 0.0

    def attemptsRemaining(self):
        return (self.maxAttempts - self.numFail)

class ProgressDialog:
    def __init__(self, label1=32181, label2=32182, label3=32183, minSampleInterval=1.0, maxUpdatesPerSecond=5):
        self.label1 = _(label1)
        self.label2 = _(label2)
        self.label3 = _(label3)
        self.minSampleInterval = minSampleInterval
        self.maxUpdatesPerSecond = 1 / maxUpdatesPerSecond

        self.dialog = None

        self.source = None
        self.total_size = 0

        self.reset()

    def reset(self):
        self.percent = 0
        self.speed = 0

        self.partial_size = 0
        self.prev_size = 0

        self.start = 0
        self.last_update = 0
        self.minutes = 0
        self.seconds = 0

        self.cancelled = False

    def setSource(self, source):
        self.source = source

    def setSize(self, total_size):
        self.total_size = total_size

    def getPercent(self):
        return self.percent

    def getSpeed(self):
        return self.speed

    def open(self, heading='CoreELEC', line1='', line2='', line3=''):
        self.dialog = xbmcgui.DialogProgress()
        self.dialog.create(heading, '%s\n%s\n%s' % (line1, line2, line3))
        self.reset()

    def update(self, chunk):
        if self.dialog and self.needsUpdate(chunk):
            line1 = '%s: %s' % (self.label1, self.source.rsplit('/', 1)[-1])
            line2 = '%s: %s KB/s' % (self.label2, f'{self.speed:,}')
            line3 = '%s: %d m %d s' % (self.label3, self.minutes, self.seconds)
            self.dialog.update(self.percent, '%s\n%s\n%s' % (line1, line2, line3))
            self.last_update = time.time()

    def close(self):
        if self.dialog:
            self.dialog.close()
        self.dialog = None

    # Calculate current speed at regular intervals, or upon completion
    def sample(self, chunk):
        self.partial_size += len(chunk)

        now = time.time()
        if self.start == 0:
            self.start = now

        elapsed = now - self.start
        if elapsed > 0 and (elapsed >= self.minSampleInterval or not chunk):
            self.speed = max(int((self.partial_size - self.prev_size) / elapsed / 1024), 1)
            remain = max(self.total_size - self.partial_size, 0)
            self.minutes = int(remain / 1024 / self.speed / 60)
            self.seconds = int(remain / 1024 / self.speed) % 60
            self.prev_size = self.partial_size
            self.start = now

        if self.total_size != 0:
            self.percent = int(self.partial_size * 100.0 / self.total_size)

    # Update the progress dialog when required, or upon completion
    def needsUpdate(self, chunk):
        if not chunk:
            return True
        else:
            return ((time.time() - self.last_update) >= self.maxUpdatesPerSecond)

    def iscanceled(self):
        if self.dialog:
            self.cancelled = self.dialog.iscanceled()
        return self.cancelled

def _(code):
    wizardComp = read_setting('coreelec', 'wizard_completed')
    if wizardComp == "True":
        codeNew = __addon__.getLocalizedString(code)
    else:
        curLang = read_setting("system", "language")
        if curLang is not None:
            lang_file = os.path.join(__cwd__, 'resources', 'language', str(curLang), 'strings.po')
            with open(lang_file, encoding='utf-8') as fp:
                contents = fp.read().split('\n\n')
                for strings in contents:
                    if str(code) in strings:
                        subString = strings.split('msgstr ')[1]
                        subStringClean = re.sub('"', '', subString)
                        codeNew = subStringClean
                        break
                    else:
                        codeNew = __addon__.getLocalizedString(code)
        else:
            codeNew = __addon__.getLocalizedString(code)
    return codeNew


def dbg_log(source, text, level=3):
    if level == 0 and os.environ.get('DEBUG', 'no') == 'no':
        return
    xbmc.log('## CoreELEC Addon ## ' + source + ' ## ' + text, level)
    if level == 4:
        tracedata = traceback.format_exc()
        if tracedata != "NoneType: None\n":
            xbmc.log(tracedata, level)

def notify(title, message, icon='icon'):
    try:
        dbg_log('oe::notify', 'enter_function', LOGDEBUG)
        msg = 'Notification("%s", "%s", 5000, "%s/%s.png")' % (
            title,
            message[0:64],
            __media__,
            icon,
            )
        xbmc.executebuiltin(msg)
        dbg_log('oe::notify', 'exit_function', LOGDEBUG)
    except Exception as e:
        dbg_log('oe::notify', 'ERROR: (' + repr(e) + ')')


def execute(command_line, get_result=0):
    try:
        dbg_log('oe::execute', 'enter_function', LOGDEBUG)
        dbg_log('oe::execute::command', command_line, LOGDEBUG)
        if get_result == 0:
            process = subprocess.Popen(command_line, shell=True, close_fds=True)
            process.wait()
        else:
            process = subprocess.Popen(command_line, shell=True, close_fds=True,
                                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            result, _ = process.communicate()
            return result
        dbg_log('oe::execute', 'exit_function', LOGDEBUG)
    except Exception as e:
        dbg_log('oe::execute', 'ERROR: (' + repr(e) + ')')


def enable_service(service):
    try:
        if os.path.exists('%s/services/%s' % (CONFIG_CACHE, service)):
            pass
        if os.path.exists('%s/services/%s.disabled' % (CONFIG_CACHE, service)):
            pass
        service_file = '%s/services/%s' % (CONFIG_CACHE, service)
    except Exception as e:
        dbg_log('oe::enable_service', 'ERROR: (' + repr(e) + ')')


def set_service_option(service, option, value):
    try:
        lines = []
        changed = False
        conf_file_name = '%s/services/%s.conf' % (CONFIG_CACHE, service)
        if os.path.isfile(conf_file_name):
            with open(conf_file_name, 'r', encoding='utf-8') as conf_file:
                for line in conf_file:
                    if option in line:
                        line = '%s=%s' % (option, value)
                        changed = True
                    lines.append(line.strip())
        if changed == False:
            lines.append('%s=%s' % (option, value))
        with open(conf_file_name, 'w', encoding='utf-8') as conf_file:
            conf_file.write('\n'.join(lines) + '\n')
    except Exception as e:
        dbg_log('oe::set_service_option', 'ERROR: (' + repr(e) + ')')


def get_service_option(service, option, default=None):
    try:
        lines = []
        conf_file_name = ''
        if os.path.exists('%s/services/%s.conf' % (CONFIG_CACHE, service)):
            conf_file_name = '%s/services/%s.conf' % (CONFIG_CACHE, service)
        if os.path.exists('%s/services/%s.disabled' % (CONFIG_CACHE, service)):
            conf_file_name = '%s/services/%s.disabled' % (CONFIG_CACHE, service)
        if os.path.exists(conf_file_name):
            with open(conf_file_name, 'r', encoding='utf-8') as conf_file:
                for line in conf_file:
                    if option in line:
                        if '=' in line:
                            default = line.strip().split('=')[-1]
        return default
    except Exception as e:
        dbg_log('oe::get_service_option', 'ERROR: (' + repr(e) + ')')


def get_service_state(service):
    try:
        if os.path.exists('%s/services/%s.conf' % (CONFIG_CACHE, service)):
            return '1'
        else:
            return '0'
    except Exception as e:
        dbg_log('oe::get_service_state', 'ERROR: (' + repr(e) + ')')


def set_service(service, options, state):
    try:
        dbg_log('oe::set_service', 'enter_function', LOGDEBUG)
        dbg_log('oe::set_service::service', repr(service), LOGDEBUG)
        dbg_log('oe::set_service::options', repr(options), LOGDEBUG)
        dbg_log('oe::set_service::state', repr(state), LOGDEBUG)
        config = {}
        changed = False

        # Service Enabled

        if state == 1:

            # Is Service alwys enabled ?

            if get_service_state(service) == '1':
                cfn = '%s/services/%s.conf' % (CONFIG_CACHE, service)
                cfo = cfn
            else:
                cfn = '%s/services/%s.conf' % (CONFIG_CACHE, service)
                cfo = '%s/services/%s.disabled' % (CONFIG_CACHE, service)
            if os.path.exists(cfo) and not cfo == cfn:
                os.remove(cfo)
            with open(cfn, 'w', encoding='utf-8') as cf:
                for option in options:
                    cf.write('%s=%s\n' % (option, options[option]))
        else:

        # Service Disabled

            cfo = '%s/services/%s.conf' % (CONFIG_CACHE, service)
            cfn = '%s/services/%s.disabled' % (CONFIG_CACHE, service)
            if os.path.exists(cfo):
                os.rename(cfo, cfn)
        if not __oe__.is_service:
            if service == 'samba':
                # smbd reads /run/samba/smb.conf, written only by samba-config.
                # Stop first so smbpasswd can replace /run/samba/smbpasswd.
                execute('systemctl stop smbd.service nmbd.service')
                execute('systemctl restart samba-config.service')
                if state == 1:
                    execute('systemctl start nmbd.service smbd.service')
            elif service in defaults._services:
                for svc in defaults._services[service]:
                    execute('systemctl restart %s' % svc)
        dbg_log('oe::set_service', 'exit_function', LOGDEBUG)
    except Exception as e:
        dbg_log('oe::set_service', 'ERROR: (' + repr(e) + ')')


def load_file(filename):
    try:
        if os.path.isfile(filename):
            objFile = open(filename, 'r', encoding='utf-8')
            content = objFile.read()
            objFile.close()
        else:
            content = ''
        return content.strip()
    except Exception as e:
        dbg_log('oe::load_file(' + filename + ')', 'ERROR: (' + repr(e) + ')')

def get_config_ini(var, def_no_value=""):
    found = def_no_value
    with xbmcvfs.configini() as config:
        found = config.get(var, def_no_value)
    return found

def set_config_ini(var, val="\'\'"):
    with xbmcvfs.configini() as config:
        config.set(var, val)

def set_dtbxml_default(node=''):
    if node == '':
        subprocess.call("/usr/lib/coreelec/dtb-xml -m", shell=True)
        return 0
    else:
        tree, root = open_dtbxml_xml(dtbxml_default)
        if tree == None or root == None:
            return -1
        node = root.findall("./%s" % node)
        if len(node) == 0:
            return -1
        tree, root = open_dtbxml_xml(dtbxml)
        if tree == None or root == None:
            return -1
        root.append(node[0])
        subprocess.call("mount -o remount,rw /flash", shell=True)
        tree.write(dtbxml, encoding='utf-8', xml_declaration=True)
        global dtb_tree, dtb_root
        dtb_tree = None
        dtb_root = None
        subprocess.call("mount -o remount,ro /flash", shell=True)
        return 0

def open_dtbxml_xml(xml, retry='yes'):
    try:
        global dtb_tree, dtb_root
        if not dtb_tree == None and not dtb_root == None:
            return dtb_tree, dtb_root
        if os.path.isfile(xml):
            dtb_tree = ET.parse(xml)
        else:
            subprocess.call("/usr/lib/coreelec/dtb-xml -m", shell=True)
            dtb_tree = ET.parse(xml)
        if dtb_tree == None:
            if set_dtbxml_default() == 0 and retry == 'yes':
                return open_dtbxml_xml(xml, 'no')
            else:
                return None
        dtb_root = dtb_tree.getroot()
        if dtb_root == None or dtb_root.tag != 'dtb-settings':
            if set_dtbxml_default() == 0 and retry == 'yes':
                return open_dtbxml_xml(xml, 'no')
            else:
                return None
    except Exception as e:
        print('oe::open_dtbxml_xml', 'ERROR: (' + repr(e) + ')')
    return dtb_tree, dtb_root

def get_dtbxml_multivalues(var, retry='yes'):
    multivalue = []
    tree, root = open_dtbxml_xml(dtbxml)
    if tree == None or root == None:
        return multivalue
    node = root.findall("./%s" % var)
    if len(node) == 0:
        if set_dtbxml_default(var) == 0 and retry == 'yes':
            return get_dtbxml_multivalues(var, 'no')
        else:
            return None
    for sub_node in list(node[0]):
        multivalue.append(sub_node.get('name'))
    return multivalue

def get_dtbxml_value(var, retry='yes'):
    tree, root = open_dtbxml_xml(dtbxml)
    if tree == None or root == None:
        return None
    node = root.findall("./%s" % var)
    if len(node) == 0:
        if set_dtbxml_default(var) == 0 and retry == 'yes':
            return get_dtbxml_value(var, 'no')
        else:
            return None
    status = node[0].get('status')
    if len(status) == 0 and retry == 'yes':
        return get_dtbxml_value(var, 'no')
    return status

def set_dtbxml_value(var, value, retry='yes'):
    tree, root = open_dtbxml_xml(dtbxml)
    if tree == None or root == None:
        return
    node = root.findall("./%s" % var)
    if len(node) == 0:
        if set_dtbxml_default(var) == 0 and retry == 'yes':
            return set_dtbxml_value(var, value, 'no')
        else:
            return None
    node[0].set('status', value)
    subprocess.call("mount -o remount,rw /flash", shell=True)
    tree.write(dtbxml, encoding='utf-8', xml_declaration=True)
    global dtb_tree, dtb_root
    dtb_tree = None
    dtb_root = None
    subprocess.call("mount -o remount,ro /flash", shell=True)

def jsonrpc(query, timeout=10):
    querystring = {"jsonrpc": "2.0", "id": 1}
    querystring.update(query)
    result_holder = [None]
    def _call():
        try:
            response = json.loads(xbmc.executeJSONRPC(json.dumps(querystring)))
            if 'result' in response:
                result_holder[0] = response['result']
        except TypeError as e:
            dbg_log('oe::jsonrpc', 'ERROR: (' + repr(e) + ')')
    t = threading.Thread(target=_call)
    t.daemon = True
    t.start()
    t.join(timeout=timeout)
    if t.is_alive():
        dbg_log('oe::jsonrpc', 'WARNING: call timed out after %ds: %s' % (timeout, query.get('method', '?')))
    return result_holder[0]

def url_quote(var):
    return urllib.parse.quote(var, safe="")


class _AuthenticatedRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        credentials = req.get_header('Authorization')
        if credentials:
            old = urllib.parse.urlsplit(req.full_url)
            new = urllib.parse.urlsplit(redirected.full_url)
            default_port = {'http': 80, 'https': 443}
            old_port = old.port if old.port is not None else default_port.get(old.scheme)
            new_port = new.port if new.port is not None else default_port.get(new.scheme)
            if (old.scheme, old.hostname, old_port) == (new.scheme, new.hostname, new_port):
                redirected.add_unredirected_header('Authorization', credentials)
        return redirected


def _prepare_url_request(url):
    if not isinstance(url, str):
        raise TypeError('URL must be a string')
    if url.startswith('/'):
        try:
            return os.fsencode(url), url
        except UnicodeEncodeError:
            return url.encode('utf-8', 'surrogateescape'), url
    if re.search(r'[\x00-\x1f\x7f]', url):
        raise ValueError('URL contains a control character')
    parts = urllib.parse.urlsplit(url)
    if parts.scheme == 'file':
        if parts.netloc.lower() not in ('', 'localhost') or not parts.path.startswith('/'):
            raise ValueError('File URL must refer to an absolute local path')
        return urllib.parse.unquote_to_bytes(parts.path), parts.path
    if parts.scheme not in ('http', 'https'):
        return urllib.request.Request(url), parts.scheme or 'URL'

    userinfo, separator, hostport = parts.netloc.rpartition('@')
    if not parts.hostname:
        raise ValueError('HTTP URL is missing a hostname')
    if hostport.startswith('['):
        hostname, _, port_suffix = hostport.partition(']')
        if not hostname.isascii() or (port_suffix and not port_suffix.startswith(':')):
            raise ValueError('Invalid IP literal in URL')
        authority = hostname + ']'
    else:
        hostname = urllib.parse.unquote(parts.hostname, errors='strict')
        authority = hostname.encode('idna').decode('ascii')
        if re.search(r'[:/?#@\[\]%\\\s]', authority):
            raise ValueError('Invalid hostname in URL')
    if parts.port is not None:
        authority += ':' + hostport.rsplit(':', 1)[-1]

    def quote_component(value, safe):
        # Preserve existing escapes, including their hex case in signed URLs.
        value = re.sub(r'%(?![0-9a-fA-F]{2})', '%25', value)
        return urllib.parse.quote(value, safe=safe + '%')

    path = quote_component(parts.path, "/:@!$&'()*+,;=")
    query = quote_component(parts.query, "/?:@!$&'()*+,;=")
    request_url = urllib.parse.urlunsplit((parts.scheme, authority, path, '', ''))
    if '?' in url.partition('#')[0]:
        request_url += '?' + query
    request = urllib.request.Request(request_url)
    if separator:
        username, _, password = userinfo.partition(':')
        user_bytes = urllib.parse.unquote_to_bytes(username)
        credentials = user_bytes + b':' + urllib.parse.unquote_to_bytes(password)
        if b':' in user_bytes or any(byte < 32 or byte == 127 for byte in credentials):
            raise ValueError('Invalid HTTP Basic credentials')
        basic_token = binascii.b2a_base64(credentials, newline=False).decode('ascii')
        request.add_unredirected_header('Authorization', 'Basic ' + basic_token)

    display_authority = ('***@' if separator else '') + authority
    display_url = urllib.parse.urlunsplit((parts.scheme, display_authority, parts.path, '', ''))
    return request, display_url


def _open_prepared_url(target, timeout):
    if isinstance(target, bytes):
        return open(target, 'rb')
    if target.has_header('Authorization'):
        opener = urllib.request.build_opener(_AuthenticatedRedirectHandler())
        return opener.open(target, timeout=timeout)
    return urllib.request.urlopen(target, timeout=timeout)


def _url_error(error):
    # Transport exceptions can contain the full request URL, including secrets.
    if isinstance(error, urllib.error.HTTPError):
        return 'HTTP status %d' % error.code
    if isinstance(error, urllib.error.URLError):
        if isinstance(error.reason, Exception):
            error = error.reason
    if isinstance(error, OSError) and error.errno is not None:
        return '%s (%s)' % (type(error).__name__, os.strerror(error.errno))
    return type(error).__name__


def load_url(url):
    display_url = 'URL'
    try:
        target, display_url = _prepare_url_request(url)
        with _open_prepared_url(target, timeout=10) as response:
            return response.read().decode('utf-8-sig').strip()
    except Exception as e:
        dbg_log('oe::load_url(' + display_url + ')', 'ERROR: (' + _url_error(e) + ')')


def download_file(source, destination, silent=False):
    display_url = 'URL'
    progress = None
    temporary_path = None
    try:
        target, display_url = _prepare_url_request(source)
        local_source = isinstance(target, bytes)
        with _open_prepared_url(target, timeout=30) as response:
            length = os.fstat(response.fileno()).st_size if local_source else response.headers.get('Content-Length')
            total_size = int(length) if length is not None else None
            progress = ProgressDialog()
            if not silent:
                progress.open()
            progress.setSource(display_url)
            progress.setSize(max(total_size or 0, 0))
            last_percent = 0

            directory = os.path.dirname(os.path.abspath(destination))
            with tempfile.NamedTemporaryFile('wb', dir=directory, prefix='.download-', delete=False) as local_file:
                temporary_path = local_file.name
                while not (progress.iscanceled() or xbmcm.abortRequested()):
                    part = response.read(32768)
                    progress.sample(part)
                    if not silent:
                        progress.update(part)
                    elif progress.getPercent() - last_percent > 5 or not part:
                        dbg_log('oe::download_file(%s)' % destination, '%d%% with %d KB/s' % (progress.getPercent(), progress.getSpeed()))
                        last_percent = progress.getPercent()
                    if not part:
                        break
                    local_file.write(part)
                if progress.iscanceled() or xbmcm.abortRequested():
                    return None
                downloaded_size = local_file.tell()
                if downloaded_size == 0 or (total_size is not None and downloaded_size != total_size):
                    dbg_log('oe::download_file(' + display_url + ')', 'ERROR: (Incomplete download)')
                    return None
                local_file.flush()
                os.fsync(local_file.fileno())

        os.replace(temporary_path, destination)
        temporary_path = None
        return destination
    except Exception as e:
        dbg_log('oe::download_file(' + display_url + ')', 'ERROR: (' + _url_error(e) + ')')
    finally:
        if temporary_path is not None:
            try:
                os.unlink(temporary_path)
            except FileNotFoundError:
                pass
            except OSError as e:
                dbg_log('oe::download_file', 'ERROR: (' + _url_error(e) + ')')
        if progress is not None:
            try:
                progress.close()
            except Exception as e:
                dbg_log('oe::download_file', 'ERROR: (' + _url_error(e) + ')')


def copy_file(source, destination, silent=False):
    try:
        dbg_log('oe::copy_file', 'SOURCE: %s, DEST: %s' % (source, destination), LOGINFO)

        source_file = open(source, 'rb')
        destination_file = open(destination, 'wb')

        progress = ProgressDialog()
        if not silent:
            progress.open()

        progress.setSource(source)
        progress.setSize(os.path.getsize(source))

        last_percent = 0

        while not (progress.iscanceled() or xbmcm.abortRequested()):
            part = source_file.read(32768)

            progress.sample(part)

            if not silent:
                progress.update(part)
            else:
                if progress.getPercent() - last_percent > 5 or not part:
                    dbg_log('oe::copy_file(%s)' % destination, '%d%% with %d KB/s' % (progress.getPercent(), progress.getSpeed()))
                    last_percent = progress.getPercent()

            if part:
                destination_file.write(part)
            else:
                break

        progress.close()
        source_file.close()
        destination_file.close()

        if progress.iscanceled() or xbmcm.abortRequested():
            os.remove(destination)
            return None

        return destination

    except Exception as e:
        dbg_log('oe::copy_file(' + source + ', ' + destination + ')', 'ERROR: (' + repr(e) + ')')


def is_busy():
    global __busy__
    return __busy__ > 0


def set_busy(state):
    global __busy__, __oe__, input_request, is_service
    try:
        if not is_service:
            if state == 1:
                __busy__ = __busy__ + 1
            else:
                __busy__ = __busy__ - 1
            dbg_log('oe::set_busy', '__busy__ = ' + str(__busy__), LOGDEBUG)
    except Exception as e:
        dbg_log('oe::set_busy', 'ERROR: (' + repr(e) + ')', LOGERROR)


def start_service():
    global dictModules, __oe__
    try:
        __oe__.is_service = True
        for strModule in sorted(dictModules, key=lambda x: list(dictModules[x].menu.keys())):
            module = dictModules[strModule]
            if hasattr(module, 'start_service') and module.ENABLED:
                module.start_service()
        __oe__.is_service = False
    except Exception as e:
        dbg_log('oe::start_service', 'ERROR: (' + repr(e) + ')')


def stop_service():
    global dictModules
    try:
        for strModule in dictModules:
            module = dictModules[strModule]
            if hasattr(module, 'stop_service') and module.ENABLED:
                module.stop_service()
        xbmc.log('## CoreELEC Addon ## STOP SERVICE DONE !')
    except Exception as e:
        dbg_log('oe::stop_service', 'ERROR: (' + repr(e) + ')')


def openWizard():
    global winOeMain, __cwd__, __oe__
    try:
        winOeMain = oeWindows.wizard('service-CoreELEC-Settings-wizard.xml', __cwd__, 'Default', oeMain=__oe__)
        winOeMain.doModal()
        winOeMain = oeWindows.mainWindow('service-CoreELEC-Settings-mainWindow.xml', __cwd__, 'Default', oeMain=__oe__)  # None
    except Exception as e:
        dbg_log('oe::openWizard', 'ERROR: (' + repr(e) + ')')

def openReleaseNotes():
    global winOeMain, __cwd__, __oe__
    try:
        RNOTES = load_file('/etc/release-notes')
        RNOTES_TITLE = 'Release Notes: CoreELEC %s' % VERSION

        #TODO: fix so this can be done in a way that doesn't leave blank line
        regex = r'\[TITLE\](.*?)\[\/TITLE\]'
        match = re.search(regex, RNOTES, re.IGNORECASE)
        if match:
          RNOTES_TITLE = match.group(1)
          RNOTES = re.sub(regex, "", RNOTES)

        CLdialog = xbmcgui.Dialog()
        CLdialog.textviewer(RNOTES_TITLE, RNOTES, 1)
    except Exception as e:
        dbg_log('oe::openChangeLog', 'ERROR: (' + repr(e) + ')')


def openConfigurationWindow():
    global winOeMain, __cwd__, __oe__, dictModules, PIN
    try:
        match = True

        if PIN.isEnabled():
            match = False

            if PIN.isDelayed():
                timeleft = PIN.delayRemaining()
                timeleft_mins, timeleft_secs = divmod(timeleft, 60)
                timeleft_hours, timeleft_mins = divmod(timeleft_mins, 60)
                xbmcDialog.ok(_(32237), _(32238) % (timeleft_mins, timeleft_secs))
                return

            while PIN.attemptsRemaining() > 0:
                lockcode = xbmcDialog.numeric(0, _(32233), bHiddenInput=True)
                if lockcode == '':
                    break

                if PIN.verify(lockcode):
                    match = True
                    PIN.success()
                    break

                PIN.fail()

                if PIN.attemptsRemaining() > 0:
                    xbmcDialog.ok(_(32234), '%d %s' % (PIN.attemptsRemaining(), _(32235)))

            if not match and PIN.attemptsRemaining() <= 0:
              xbmcDialog.ok(_(32234), _(32236))
              return

        if match == True:
            winOeMain = oeWindows.mainWindow('service-CoreELEC-Settings-mainWindow.xml', __cwd__, 'Default', oeMain=__oe__)
            winOeMain.doModal()
            for strModule in dictModules:
                dictModules[strModule].exit()
            winOeMain = None
            del winOeMain

    except Exception as e:
        dbg_log('oe::openConfigurationWindow', 'ERROR: (' + repr(e) + ')')

def standby_devices():
    global dictModules
    try:
        if 'bluetooth' in dictModules:
            dictModules['bluetooth'].standby_devices()
    except Exception as e:
        dbg_log('oe::standby_devices', 'ERROR: (' + repr(e) + ')')

def _parse_config(contents):
    xml_conf = minidom.parseString(contents)
    if xml_conf.documentElement.tagName == 'libreelec':
        for node in xml_conf.getElementsByTagName('libreelec'):
            xml_conf.renameNode(node, node.namespaceURI, 'coreelec')
    return xml_conf


def load_config():
    try:
        with conf_lock:
            try:
                with open(configFile, 'rb') as config_file:
                    contents = config_file.read()
            except FileNotFoundError:
                contents = b''
            if contents:
                return _parse_config(contents)
            return _parse_config(b'<coreelec><addon_config/><settings/></coreelec>')
    except Exception as e:
        dbg_log('oe::load_config', 'ERROR: (' + repr(e) + ')')


def _sync_directory(directory):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write_config(config_path, xml_conf):
    contents = xml_conf.toprettyxml().encode('utf-8')
    minidom.parseString(contents)
    directory = os.path.dirname(os.path.abspath(config_path))
    os.makedirs(directory, exist_ok=True)
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile('wb', dir=directory, prefix='.oe-settings-', delete=False) as config_file:
            temporary_path = config_file.name
            config_file.write(contents)
            config_file.flush()
            os.fsync(config_file.fileno())
        os.replace(temporary_path, config_path)
        temporary_path = None
        try:
            _sync_directory(directory)
        except OSError as e:
            dbg_log('oe::save_config', 'ERROR: (Directory sync failed: ' + str(e) + ')')
    finally:
        if temporary_path is not None:
            os.unlink(temporary_path)


def save_config(xml_conf):
    try:
        with conf_lock:
            _write_config(configFile, xml_conf)
        return True
    except Exception as e:
        dbg_log('oe::save_config', 'ERROR: (' + str(e) + ')')
        return False


def _migrate_settings(config_path, legacy_dir):
    directory = os.path.dirname(config_path)
    if os.path.isdir(directory):
        return
    if not os.path.isdir(legacy_dir):
        os.makedirs(directory, exist_ok=True)
        return

    parent = os.path.dirname(directory)
    os.makedirs(parent, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=parent, prefix='.oe-migrate-') as scratch:
        staging = os.path.join(scratch, 'addon_data')
        shutil.copytree(legacy_dir, staging)
        staged_config = os.path.join(staging, os.path.basename(config_path))
        if os.path.isfile(staged_config):
            with open(staged_config, 'rb') as config_file:
                contents = config_file.read()
            if contents:
                _write_config(staged_config, _parse_config(contents))
        os.replace(staging, directory)
    _sync_directory(parent)


def read_module(module):
    try:
        xml_conf = load_config()
        xml_settings = xml_conf.getElementsByTagName('settings')
        for xml_setting in xml_settings:
            for xml_modul in xml_setting.getElementsByTagName(module):
                return xml_modul
    except Exception as e:
        dbg_log('oe::read_module', 'ERROR: (' + repr(e) + ')')


def read_node(node_name):
    try:
        xml_conf = load_config()
        xml_node = xml_conf.getElementsByTagName(node_name)
        value = {}
        for xml_main_node in xml_node:
            value[xml_main_node.nodeName] = {}
            for xml_sub_node in xml_main_node.childNodes:
                if len(xml_sub_node.childNodes) == 0:
                    continue
                value[xml_main_node.nodeName][xml_sub_node.nodeName] = {}
                for xml_value in xml_sub_node.childNodes:
                    if hasattr(xml_value.firstChild, 'nodeValue'):
                        value[xml_main_node.nodeName][xml_sub_node.nodeName][xml_value.nodeName] = xml_value.firstChild.nodeValue
                    else:
                        value[xml_main_node.nodeName][xml_sub_node.nodeName][xml_value.nodeName] = ''
        return value
    except Exception as e:
        dbg_log('oe::read_node', 'ERROR: (' + repr(e) + ')')


def remove_node(node_name):
    try:
        with conf_lock:
            xml_conf = load_config()
            if xml_conf is None:
                return
            xml_node = xml_conf.getElementsByTagName(node_name)
            for xml_main_node in xml_node:
                xml_main_node.parentNode.removeChild(xml_main_node)
            save_config(xml_conf)
    except Exception as e:
        dbg_log('oe::remove_node', 'ERROR: (' + repr(e) + ')')


def read_setting(module, setting, default=None):
    try:
        xml_conf = load_config()
        if xml_conf is None:
            return default
        xml_settings = xml_conf.getElementsByTagName('settings')
        value = default
        for xml_setting in xml_settings:
            for xml_modul in xml_setting.getElementsByTagName(module):
                for xml_modul_setting in xml_modul.getElementsByTagName(setting):
                    text = [node.data for node in xml_modul_setting.childNodes
                            if node.nodeType in (minidom.Node.TEXT_NODE, minidom.Node.CDATA_SECTION_NODE)]
                    if text:
                        value = ''.join(text)
        return value
    except Exception as e:
        dbg_log('oe::read_setting', 'ERROR: (' + repr(e) + ')')


def write_setting(module, setting, value, main_node='settings'):
    try:
        with conf_lock:
            xml_conf = load_config()
            if xml_conf is None:
                return False
            sections = xml_conf.getElementsByTagName(main_node)
            if not sections:
                section = xml_conf.createElement(main_node)
                xml_conf.documentElement.appendChild(section)
                sections = [section]
            modules = [node for section in sections for node in section.getElementsByTagName(module)]
            if not modules:
                module_node = xml_conf.createElement(module)
                sections[-1].appendChild(module_node)
                modules = [module_node]
            settings = [node for module_node in modules for node in module_node.getElementsByTagName(setting)]
            if settings:
                setting_node = settings[-1]
                for node in list(setting_node.childNodes):
                    if node.nodeType in (minidom.Node.TEXT_NODE, minidom.Node.CDATA_SECTION_NODE):
                        setting_node.removeChild(node)
            else:
                setting_node = xml_conf.createElement(setting)
                modules[-1].appendChild(setting_node)
            setting_node.appendChild(xml_conf.createTextNode(value))
            return save_config(xml_conf)
    except Exception as e:
        dbg_log('oe::write_setting', 'ERROR: (' + repr(e) + ')')
        return False


def load_modules():

  # # load coreelec configuration modules

    try:
        global dictModules, __oe__, __cwd__, init_done
        for strModule in dictModules:
            dictModules[strModule] = None
        dict_names = {}
        dictModules = {}
        for file_name in sorted(os.listdir(__cwd__ + '/resources/lib/modules')):
            if not file_name.startswith('__') and (file_name.endswith('.py') or file_name.endswith('.pyc')):
                (name, ext) = file_name.split('.')
                dict_names[name] = None
        for module_name in dict_names:
            try:
                if not module_name in dictModules:
                    dictModules[module_name] = getattr(__import__(module_name), module_name)(__oe__)
                    if hasattr(defaults, module_name):
                        for key in getattr(defaults, module_name):
                            setattr(dictModules[module_name], key, getattr(defaults, module_name)[key])
            except Exception as e:
                dbg_log('oe::MAIN(loadingModules)(strModule)', 'ERROR: (' + repr(e) + ')')
    except Exception as e:
        dbg_log('oe::MAIN(loadingModules)', 'ERROR: (' + repr(e) + ')')


def timestamp():
    now = time.time()
    localtime = time.localtime(now)
    return time.strftime('%Y%m%d%H%M%S', localtime)


def split_dialog_text(text):
    ret = [''] * 3
    txt = re.findall(r'.{1,60}(?:\W|$)', text)
    for x in range(0, 2):
        if len(txt) > x:
            ret[x] = txt[x]
    return ret


def reboot_counter(seconds=10, title=' '):
    reboot_dlg = xbmcgui.DialogProgress()
    reboot_dlg.create('CoreELEC %s' % title, ' ')
    reboot_dlg.update(0)
    wait_time = seconds
    while seconds >= 0 and not (reboot_dlg.iscanceled() or xbmcm.abortRequested()):
        progress = round(1.0 * seconds / wait_time * 100)
        reboot_dlg.update(int(progress), _(32329) % seconds)
        xbmcm.waitForAbort(1)
        seconds = seconds - 1
    if reboot_dlg.iscanceled() or xbmcm.abortRequested():
        return 0
    else:
        return 1


def exit():
    global WinOeSelect, winOeMain, __addon__, __cwd__, __oe__, _, dictModules

    # del winOeMain

    del dictModules
    del __addon__
    del __oe__
    del _


# fix for xml printout

def fixed_writexml(self, writer, indent='', addindent='', newl=''):
    writer.write(indent + '<' + self.tagName)
    attrs = self._get_attributes()
    for name in sorted(attrs.keys()):
        writer.write(' %s=%s' % (name, quoteattr(attrs[name].value)))
    if not self.childNodes:
        writer.write('/>%s' % newl)
        return

    text_nodes = (minidom.Node.TEXT_NODE, minidom.Node.CDATA_SECTION_NODE)
    if any(node.nodeType in text_nodes and (len(self.childNodes) == 1 or node.data.strip())
           for node in self.childNodes):
        writer.write('>')
        for node in self.childNodes:
            node.writexml(writer, '', '', '')
        writer.write('</%s>%s' % (self.tagName, newl))
        return
    writer.write('>%s' % newl)
    for node in self.childNodes:
        if node.nodeType != minidom.Node.TEXT_NODE:
            node.writexml(writer, indent + addindent, addindent, newl)
    writer.write('%s</%s>%s' % (indent, self.tagName, newl))


def parse_os_release():
    os_release_fields = re.compile(r'(?!#)(?P<key>.+)=(?P<quote>[\'\"]?)(?P<value>.+)(?P=quote)$')
    os_release_unescape = re.compile(r'\\(?P<escaped>[\'\"\\])')
    try:
        with open('/etc/os-release', encoding='utf-8') as f:
            info = {}
            for line in f:
                m = re.match(os_release_fields, line)
                if m is not None:
                    key = m.group('key')
                    value = re.sub(os_release_unescape, r'\g<escaped>', m.group('value'))
                    info[key] = value
            return info
    except OSError:
        return None


def get_os_release():
    distribution = version_id = version = architecture = build = project = device = builder_name = builder_version = last_stable = ''
    os_release_info = parse_os_release()
    if os_release_info is not None:
        if 'NAME' in os_release_info:
            distribution = os_release_info['NAME']
        if 'VERSION_ID' in os_release_info:
            version_id = os_release_info['VERSION_ID']
        if 'VERSION' in os_release_info:
            version = os_release_info['VERSION']
        if 'COREELEC_ARCH' in os_release_info:
            architecture = os_release_info['COREELEC_ARCH']
        if 'COREELEC_BUILD' in os_release_info:
            build = os_release_info['COREELEC_BUILD']
        if 'COREELEC_PROJECT' in os_release_info:
            project = os_release_info['COREELEC_PROJECT']
        if 'COREELEC_DEVICE' in os_release_info:
            device = os_release_info['COREELEC_DEVICE']
        if 'BUILDER_NAME' in os_release_info:
            builder_name = os_release_info['BUILDER_NAME']
        if 'BUILDER_VERSION' in os_release_info:
            builder_version = os_release_info['BUILDER_VERSION']
        if 'LAST_STABLE' in os_release_info:
            last_stable = os_release_info['LAST_STABLE']
        return (
            distribution,
            version_id,
            version,
            architecture,
            build,
            project,
            device,
            builder_name,
            builder_version,
            last_stable
            )

minidom.Element.writexml = fixed_writexml

############################################################################################
# Base Environment
############################################################################################

os_release_data = get_os_release()
DISTRIBUTION = os_release_data[0]
VERSION_ID = os_release_data[1]
VERSION = os_release_data[2]
ARCHITECTURE = os_release_data[3]
BUILD = os_release_data[4]
PROJECT = os_release_data[5]
DEVICE = os_release_data[6]
BUILDER_NAME = os_release_data[7]
BUILDER_VERSION = os_release_data[8]
LAST_STABLE = os_release_data[9]
DOWNLOAD_DIR = '/storage/downloads'
XBMC_USER_HOME = os.environ.get('XBMC_USER_HOME', '/storage/.kodi')
CONFIG_CACHE = os.environ.get('CONFIG_CACHE', '/storage/.cache')
USER_CONFIG = os.environ.get('USER_CONFIG', '/storage/.config')
TEMP = '%s/temp/' % XBMC_USER_HOME
winOeMain = oeWindows.mainWindow('service-CoreELEC-Settings-mainWindow.xml', __cwd__, 'Default', oeMain=__oe__)
if os.path.exists('/etc/machine-id'):
    SYSTEMID = load_file('/etc/machine-id')
else:
    SYSTEMID = os.environ.get('SYSTEMID', '')

if PROJECT == 'RPi':
  RPI_CPU_VER = execute('vcgencmd otp_dump 2>/dev/null | grep 30: | cut -c8', get_result=1).replace('\n','')
else:
  RPI_CPU_VER = ''

configini = '/flash/config.ini'
dtbxml = '/flash/dtb.xml'
dtbxml_default = '/usr/share/bootloader/dtb.xml'
dtb_tree = None
dtb_root = None
BOOT_STATUS = load_file('/storage/.config/boot.status')
BOOT_HINT = load_file('/storage/.config/boot.hint')

if os.path.getsize('/etc/release-notes') > 1:
  HAS_RNOTES = 1
else:
  HAS_RNOTES = 0

############################################################################################

configFile = '%s/userdata/addon_data/service.coreelec.settings/oe_settings.xml' % XBMC_USER_HOME
try:
    _migrate_settings(configFile, '%s/userdata/addon_data/service.libreelec.settings' % XBMC_USER_HOME)
except Exception as e:
    dbg_log('oe::migrate_settings', 'ERROR: (' + repr(e) + ')')
try:
    os.makedirs('%s/services' % CONFIG_CACHE, exist_ok=True)
except OSError as e:
    dbg_log('oe::initialize_services', 'ERROR: (' + repr(e) + ')')

PIN = PINStorage()
