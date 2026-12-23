"""Off-Windows tests for RetroPauseMenu logic. Run: python test_pausemenu.py"""
import os, socket, sys, tempfile, threading, time, unittest
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pausemenu as pm

REAL_ARGS = ['Q:\\RetroBat\\emulationstation\\emulatorLauncher.exe', '-gameinfo',
             'C:\\Users\\player\\AppData\\Local\\Temp\\emulationstation.tmp\\game.xml',
             '-p1index', '1', '-system', 'wiiu', '-emulator', 'cemu', '-core', '-rom',
             'Q:\\RetroBat\\roms\\wiiu\\Mario Kart 8 (USA) (En,Fr,Es) (Rev 5).wux']

class T(unittest.TestCase):
    def test_args_real_line_with_empty_core(self):
        a = pm.parse_launcher_args(REAL_ARGS)
        self.assertEqual(a['system'], 'wiiu'); self.assertEqual(a['emulator'], 'cemu')
        self.assertEqual(a['core'], ''); self.assertTrue(a['rom'].endswith('(Rev 5).wux'))
        self.assertTrue(a['gameinfo'].endswith('game.xml'))

    def test_title(self):
        self.assertEqual(pm.clean_title(REAL_ARGS[-1]), 'Mario Kart 8')
        self.assertEqual(pm.clean_title('Q:\\x\\Resident Evil 4 (US).m3u'), 'Resident Evil 4')
        self.assertEqual(pm.clean_title(''), 'Unknown game')

    def test_battery(self):
        self.assertEqual(pm.battery_text(1, 3), 'N/A')      # wired
        self.assertEqual(pm.battery_text(0xFF, 2), 'N/A')   # unknown
        self.assertEqual(pm.battery_text(None, None), 'N/A')
        self.assertEqual(pm.battery_text(3, 3), 'Full'); self.assertEqual(pm.battery_text(2, 1), 'Low')

    def test_hold(self):
        d = pm.HoldDetector(pm.combo_mask(['BACK']), 2000); B = pm.BUTTONS['BACK']
        self.assertFalse(d.update({0: B}, 0.0)); self.assertFalse(d.update({0: B}, 1.9))
        self.assertTrue(d.update({0: B}, 2.0)); self.assertFalse(d.update({0: B}, 3.0))  # fires once
        self.assertFalse(d.update({0: B | pm.BUTTONS['START']}, 3.1))                  # other button resets
        self.assertFalse(d.update({0: B}, 3.2)); self.assertTrue(d.update({0: B}, 5.3))
        self.assertFalse(d.update({}, 6)); self.assertFalse(d.update({1: B}, 6.5))       # per pad
        with self.assertRaises(ValueError): pm.combo_mask(['NOPE'])

    def test_game_info(self):
        with tempfile.TemporaryDirectory() as t:
            os.makedirs(os.path.join(t, 'media'))
            art = os.path.join(t, 'media', 'box.png'); open(art, 'wb').close()
            rom = os.path.join(t, 'game.md')
            x = os.path.join(t, 'game.xml')
            open(x, 'w').write('<?xml version="1.0"?><game><name>Sonic &amp; Knuckles</name>'
                               '<image>./media/missing.png</image><thumbnail>./media/box.png</thumbnail></game>')
            gi = pm.read_game_info(x, rom)
            self.assertEqual(gi['name'], 'Sonic & Knuckles'); self.assertEqual(os.path.normpath(gi['image']), art)
            self.assertEqual(pm.read_game_info(os.path.join(t, 'nope.xml'), rom), {'name': None, 'image': None})

    def test_states(self):
        with tempfile.TemporaryDirectory() as t:
            d = os.path.join(t, 'libretro.genesis_plus_gx'); os.makedirs(d)
            base = '6-Pak (USA) [!]'
            for i, n in enumerate(['.state', '.state3', '.state3.png', '.state.auto']):
                p = os.path.join(d, base + n); open(p, 'w').close(); os.utime(p, (100 + i, 100 + i))
            fs = pm.find_state_files(t, base)
            self.assertEqual(sorted(s for _, s, _ in fs), [0, 3])
            self.assertEqual(pm.newest_state(fs)[1], 3)
            before = fs; p = os.path.join(d, base + '.state4'); open(p, 'w').close()
            self.assertEqual([s for _, s, _ in pm.changed_states(before, pm.find_state_files(t, base))], [4])

    def test_support_and_messages(self):
        self.assertEqual(pm.save_support('libretro'), 'retroarch')
        self.assertEqual(pm.feature_message('save', 'cemu'), 'Cemu does not support save states.')
        self.assertEqual(pm.save_support('dolphin'), 'standalone')          # Dolphin saves now, no "coming soon"
        self.assertEqual(pm.emulator_name('libretro', 'genesis_plus_gx'), 'RetroArch (genesis_plus_gx)')
        self.assertIn('Eden', pm.feature_message('load', 'eden'))

    def fake_retroarch(self, sd, base, start_slot, auto_index=False, report_dir=True):
        """Behaves like RetroArch 1.22: SAVE_STATE writes to ITS current slot (-1 = .state.auto);
        with auto_index it first moves to highest existing slot + 1. Slot can't be queried."""
        srv = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); srv.bind(('127.0.0.1', 0))
        state = {'slot': start_slot, 'got': [], 'n': 0}
        def suffix(n): return '.state.auto' if n < 0 else ('.state' if n == 0 else f'.state{n}')
        def serve():
            while True:
                data, addr = srv.recvfrom(4096); cmd = data.decode(); state['got'].append(cmd)
                if cmd == 'GET_STATUS': srv.sendto(b'GET_STATUS PAUSED cps3,Game,crc32=0', addr)
                elif cmd == 'GET_CONFIG_PARAM savestate_directory':
                    srv.sendto(('GET_CONFIG_PARAM savestate_directory ' + (sd if report_dir else 'unsupported')).encode(), addr)
                elif cmd == 'STATE_SLOT_PLUS': state['slot'] += 1
                elif cmd == 'STATE_SLOT_MINUS': state['slot'] = max(-1, state['slot'] - 1)
                elif cmd == 'SAVE_STATE':
                    if auto_index:
                        nums = [pm.parse_state_name(f)[1] for f in os.listdir(sd) if pm.parse_state_name(f)]
                        state['slot'] = max([n for n in nums if n >= 0], default=-1) + 1
                    state['n'] += 1
                    f = os.path.join(sd, base + suffix(state['slot']))
                    open(f, 'w').write(f'NEW{state["n"]}'); open(f + '.png', 'w').write(f'PNG{state["n"]}')
                elif cmd.startswith('LOAD_STATE_SLOT'): srv.sendto(data, addr)
                elif cmd == 'STOP': srv.close(); break
        th = threading.Thread(target=serve, daemon=True); th.start()
        return pm.RetroArch(srv.getsockname()[1]), state, th

    def _put(self, path, text):
        open(path, 'w').write(text); open(path + '.png', 'w').write('P' + text)

    def test_save_lands_in_chosen_slot_whatever_retroarch_slot_is(self):
        with tempfile.TemporaryDirectory() as t:
            sd = os.path.join(t, 'libretro.snes9x'); os.makedirs(sd); base = 'American Tail, An (USA)'
            # The real failure: RetroArch sitting on the Auto slot (-1), with an autosave already there
            self._put(os.path.join(sd, base + '.state.auto'), 'AUTO')
            ra, st, th = self.fake_retroarch(sd, base, start_slot=-1)
            k, msg, _ = pm.ra_save_slot(ra, 0, 0, t, base, wait_s=3)
            self.assertEqual((k, msg), ('ok', 'Saved to slot 0.'))
            self.assertEqual(open(os.path.join(sd, base + '.state')).read(), 'NEW1')
            self.assertEqual(open(os.path.join(sd, base + '.state.png')).read(), 'PNG1')
            self.assertEqual(open(os.path.join(sd, base + '.state.auto')).read(), 'AUTO')   # autosave restored
            self.assertEqual(open(os.path.join(sd, base + '.state.auto.png')).read(), 'PAUTO')
            # RetroArch on slot 0 (which now holds a save) and the user picks a new slot:
            st['slot'] = 0
            k, msg, _ = pm.ra_save_slot(ra, 0, 1, t, base, wait_s=3)
            self.assertEqual(open(os.path.join(sd, base + '.state1')).read(), 'NEW2')
            self.assertEqual(open(os.path.join(sd, base + '.state')).read(), 'NEW1')        # not overwritten
            # Overwrite chosen on purpose: slot 1 replaced, nothing else touched
            st['slot'] = 7
            pm.ra_save_slot(ra, 0, 1, t, base, wait_s=3)
            self.assertEqual(open(os.path.join(sd, base + '.state1')).read(), 'NEW3')
            self.assertFalse(os.path.exists(os.path.join(sd, base + '.state7')))
            saves = pm.list_saves(t, base)
            self.assertEqual(sorted(x['slot'] for x in saves), [0, 1])                     # .auto not listed
            self.assertTrue(all(x['thumb'] for x in saves))
            self.assertEqual(pm.ra_load_slot(ra, 1), ('ok', 'Loaded slot 1.'))
            self.assertEqual(os.listdir(tempfile.gettempdir()).count('pausemenu-'), 0)
            ra.send('STOP'); th.join(2)

    def test_save_with_retroarch_auto_increment(self):
        with tempfile.TemporaryDirectory() as t:
            sd = os.path.join(t, 'libretro.genesis_plus_gx'); os.makedirs(sd); base = 'Alien 3'
            self._put(os.path.join(sd, base + '.state'), 'OLD0')
            ra, st, th = self.fake_retroarch(sd, base, start_slot=0, auto_index=True, report_dir=False)
            k, msg, _ = pm.ra_save_slot(ra, 0, 0, t, base, wait_s=3)          # user overwrites slot 0
            self.assertEqual(k, 'ok')
            self.assertEqual(open(os.path.join(sd, base + '.state')).read(), 'NEW1')
            self.assertFalse(os.path.exists(os.path.join(sd, base + '.state1')))
            ra.send('STOP'); th.join(2)

    def test_save_core_without_states(self):
        with tempfile.TemporaryDirectory() as t:
            srv = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); srv.bind(('127.0.0.1', 0))
            def serve():
                for _ in range(3):
                    data, addr = srv.recvfrom(4096)
                    if data.startswith(b'GET_'): srv.sendto(b'GET_STATUS PLAYING x', addr)
            threading.Thread(target=serve, daemon=True).start()
            k, msg, _ = pm.ra_save_slot(pm.RetroArch(srv.getsockname()[1]), 0, 0, t, 'g', wait_s=1)
            self.assertEqual(k, 'error'); self.assertIn('may not support save states', msg)
            srv.close()

    def test_state_names(self):
        self.assertEqual(pm.parse_state_name('X (USA).state'), ('X (USA)', 0))
        self.assertEqual(pm.parse_state_name('X (USA).state12'), ('X (USA)', 12))
        self.assertEqual(pm.parse_state_name('X (USA).state.auto'), ('X (USA)', -1))
        self.assertIsNone(pm.parse_state_name('X (USA).state1.png'))
        self.assertEqual([pm.state_suffix(n) for n in (-1, 0, 3)], ['.state.auto', '.state', '.state3'])

    def test_retroarch_remote_off(self):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.bind(('127.0.0.1', 0)); port = s.getsockname()[1]; s.close()
        k, msg, now = pm.ra_save_slot(pm.RetroArch(port), 3, 5, '/nonexistent', 'x')
        self.assertEqual((k, now), ('error', 3)); self.assertIn('remote control off', msg)
        self.assertEqual(pm.ra_load_slot(pm.RetroArch(port), 1)[0], 'error')

    def test_slot_helpers(self):
        self.assertEqual(pm.next_free_slot([]), 0)
        now = time.mktime((2026, 11, 2, 1, 50, 0, 0, 0, -1))
        self.assertEqual(pm.format_when(now - 600, now), 'Today 01:40')
        self.assertEqual(pm.format_when(now - 3 * 3600, now), 'Yesterday 22:50')
        self.assertEqual(pm.format_when(time.mktime((2026, 10, 24, 1, 50, 0, 0, 0, -1)), now), '24 Oct 01:50')

    def test_read_cfg_value(self):
        with tempfile.TemporaryDirectory() as t:
            p = os.path.join(t, 'r.cfg'); open(p, 'w', newline='').write('a = "1"\r\nstate_slot = "3"\r\n')
            self.assertEqual(pm.read_cfg_value(p, 'state_slot'), '3'); self.assertIsNone(pm.read_cfg_value(p, 'zz'))
        real = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'emulators', 'retroarch', 'retroarch.cfg')
        if os.path.exists(real):
            self.assertEqual(pm.read_cfg_value(real, 'network_cmd_enable'), 'true')
            self.assertTrue(pm.read_cfg_value(real, 'state_slot').lstrip('-').isdigit())

    def test_image_helpers(self):
        from PIL import Image
        shot = Image.new("RGB", (384, 224), "red")                 # CPS3-sized screenshot
        im = pm.cover_rounded(shot, 360, 202, 12)
        self.assertEqual(im.size, (360, 202))                      # fills the whole card
        self.assertEqual(im.getpixel((0, 0))[3], 0)               # rounded corner transparent
        self.assertEqual(im.getpixel((180, 101))[3], 255)         # centre opaque
        art = pm.contain_rounded(Image.new("RGB", (600, 840)), 340, 440, 18)
        self.assertTrue(art.width <= 340 and art.height <= 440)
        self.assertAlmostEqual(art.width / art.height, 600 / 840, places=2)   # box art never cropped
        self.assertTrue(pm.is_blank(Image.new("RGB", (100, 50), "black")))
        self.assertFalse(pm.is_blank(shot))
        for src in (None, Image.new("RGB", (64, 36), "black"), shot):          # capture failed / black / real
            bg = pm.make_background(src, 320, 180, 100)
            self.assertEqual(bg.size, (320, 180))
        self.assertEqual([pm.battery_bars(x) for x in ("Empty", "Low", "Medium", "Full", "N/A")], [0, 1, 2, 3, -1])

    def test_aspect_override_files(self):
        with tempfile.TemporaryDirectory() as t:
            f = pm.override_path(t, "FB Alpha 2012 CPS-3", "sfiii3")
            self.assertIsNone(pm.read_override_aspect(f))                      # no file -> default
            pm.write_override_aspect(f, 0)
            self.assertEqual(pm.read_override_aspect(f), 0)
            self.assertEqual(pm.aspect_key_for_index(0), "4/3")
            with open(f, "a") as fh: fh.write('video_smooth = "true"\n')       # someone else's setting
            pm.write_override_aspect(f, 24)
            self.assertEqual(pm.read_override_aspect(f), 24)
            self.assertEqual(open(f).read().count("aspect_ratio_index"), 1)
            pm.clear_override_aspect(f)                                         # keeps the other setting
            self.assertTrue(os.path.exists(f)); self.assertIsNone(pm.read_override_aspect(f))
            self.assertIn("video_smooth", open(f).read())
            g = pm.override_path(t, "Core", "game"); pm.write_override_aspect(g, 1); pm.clear_override_aspect(g)
            self.assertFalse(os.path.exists(g))                                 # only ours -> file removed
            self.assertEqual(pm.aspect_key_for_index(None), "default")

    def test_real_core_names(self):
        root = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
        if os.path.isdir(os.path.join(root, 'emulators', 'retroarch', 'info')):
            self.assertEqual(pm.core_display_name(root, 'genesis_plus_gx'), 'Genesis Plus GX')
            self.assertEqual(pm.core_display_name(root, 'fbalpha2012_cps3'), 'FB Alpha 2012 CPS-3')
            self.assertIsNone(pm.core_display_name(root, 'no_such_core'))

    def fake_retrobat(self, ok=True):
        import http.server
        got = []
        class H(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers['Content-Length'])).decode()
                got.append((self.path, body)); self.send_response(200 if ok else 500); self.end_headers(); self.wfile.write(b'OK')
            def log_message(self, *a): pass
        srv = http.server.HTTPServer(('127.0.0.1', 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        return srv, got

    def test_es_launch(self):
        srv, got = self.fake_retrobat()
        rom = 'Q:\\RetroBat\\roms\\cps3\\sfiii3.zip'
        self.assertTrue(pm.es_launch(rom, port=srv.server_address[1], attempts=1))
        self.assertEqual(got, [('/launch', rom)]); srv.shutdown()
        s = socket.socket(); s.bind(('127.0.0.1', 0)); port = s.getsockname()[1]; s.close()
        self.assertFalse(pm.es_launch(rom, port=port, attempts=2, delay=0.05))  # RetroBat not answering

    def test_apply_aspect_full_sequence(self):
        with tempfile.TemporaryDirectory() as t:
            sd = os.path.join(t, 'libretro.core'); os.makedirs(sd); base = 'sfiii3'
            open(os.path.join(sd, base + '.state'), 'w').close()                # an existing save in slot 0
            ra, st, th = self.fake_retroarch(sd, base, start_slot=0)
            order = []
            applied = []
            res = pm.apply_aspect_retroarch(ra, 0, t, base, lambda: applied.append('4/3') or order.append('set'), '4:3',
                                            quit_game=lambda: order.append('quit'),
                                            launch_game=lambda: order.append('launch') or True, wait_s=3)
            self.assertEqual(res, ('ok', 'Aspect set to 4:3; restored slot 1.', 1))
            self.assertEqual(applied, ['4/3'])
            self.assertEqual(order, ['set', 'quit', 'launch'])           # setting written before the game closes
            self.assertIn('LOAD_STATE_SLOT 1', st['got'])
            self.assertEqual(open(os.path.join(sd, base + '.state')).read(), '')      # existing save kept
            end = time.monotonic() + 2                    # sent without a reply: give the fake server a moment
            while not any(c.startswith('SHOW_MSG') for c in st['got']) and time.monotonic() < end:
                time.sleep(0.02)
            self.assertTrue(any(c.startswith('SHOW_MSG Aspect ratio: 4:3') for c in st['got']))
            # RetroBat can't relaunch -> aspect still saved, user told which slot holds their place
            res = pm.apply_aspect_retroarch(ra, 1, t, base, lambda: applied.append(None), 'Default (RetroBat)',
                                            quit_game=lambda: None, launch_game=lambda: False, wait_s=1)
            self.assertEqual(res[0], 'partial'); self.assertIn('slot 2', res[1])
            self.assertEqual(applied, ['4/3', None])
            ra.send('STOP'); th.join(2)
        # RetroArch not answering -> nothing changed, game not closed
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.bind(('127.0.0.1', 0)); port = s.getsockname()[1]; s.close()
        with tempfile.TemporaryDirectory() as t:
            quits, applied = [], []
            res = pm.apply_aspect_retroarch(pm.RetroArch(port), 0, t, 'g', lambda: applied.append(1), '16:9',
                                            quit_game=lambda: quits.append(1), launch_game=lambda: True, wait_s=1)
            self.assertEqual(res[0], 'error'); self.assertEqual(applied, []); self.assertEqual(quits, [])

    def test_config(self):
        with tempfile.TemporaryDirectory() as t:
            p = os.path.join(t, 'c.json'); open(p, 'w').write('{"hold_ms": 1500, "bogus": 1}')
            c = pm.load_config(p); self.assertEqual(c['hold_ms'], 1500); self.assertNotIn('bogus', c)
            open(p, 'w').write('{broken'); self.assertEqual(pm.load_config(p), pm.DEFAULT_CONFIG)

    def test_real_system_fullname(self):
        root = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
        if os.path.exists(os.path.join(root, 'emulationstation', '.emulationstation', 'es_systems.cfg')):
            pm._FULLNAMES.clear()
            self.assertNotEqual(pm.system_fullname(root, 'megadrive'), 'MEGADRIVE')

    # ---- standalone emulators -------------------------------------------
    FEAT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', 'emulationstation',
                                        '.emulationstation', 'es_features.cfg'))

    def test_aspect_feature_real_file(self):
        if not os.path.exists(self.FEAT):
            self.skipTest('no es_features.cfg')
        d = pm.aspect_feature(self.FEAT, 'dolphin')
        self.assertEqual(d['key'], 'ratio')
        self.assertEqual([v for v, _ in d['choices']], ['16/9', '4/3', 'Stretched'])
        self.assertEqual(d['choices'][0][1], '16:9')
        expect = {'pcsx2': 'ratio', 'xemu': 'xemu_ratio', 'xemu-chihiro': 'xemu_ratio', 'cemu': 'stretch',
                  'duckstation': 'psx_ratio', 'ppsspp': 'ppsspp_ratio', 'flycast': 'flycast_ratio',
                  'redream': 'redream_aspect', 'rpcs3': 'rpcs3_ratio', 'ryujinx': 'aspect_ratio',
                  'eden': 'eden_ratio', 'citron': 'citron_ratio', 'demul': 'demul_ratio',
                  'supermodel': 'widescreen', 'hypseus': 'hypseus_stretch', 'dolphin-triforce': 'ratio',
                  'cxbx': 'ratio', 'yuzu': 'yuzu_ratio', 'sudachi': 'sudachi_ratio'}
        for emu, key in expect.items():
            d = pm.aspect_feature(self.FEAT, emu)
            self.assertIsNotNone(d, emu); self.assertEqual(d['key'], key, emu)
            self.assertTrue(d['choices'], emu)
        for emu in ('vita3k', 'solarus', 'vpinball', 'nonexistent'):
            self.assertIsNone(pm.aspect_feature(self.FEAT, emu), emu)
        self.assertEqual(pm.aspect_feature(self.FEAT, 'hypseus')['choices'], [('1', 'Stretch to screen')])

    def test_feature_message_aspect(self):
        self.assertEqual(pm.feature_message('aspect', 'vita3k'), 'Vita3K does not support changing the aspect ratio.')

    def test_es_game_key(self):
        self.assertEqual(pm.es_game_key('gamecube', 'Q:\\R\\roms\\gamecube\\1080 Avalanche (USA).rvz', 'ratio'),
                         'gamecube["1080 Avalanche (USA).rvz"].ratio')
        self.assertEqual(pm.es_game_key('ps2', 'Q:\\a\\b=c#d.iso', 'ratio'), 'ps2["bcd.iso"].ratio')

    def _settings(self, d):
        path = os.path.join(d, 'es_settings.cfg')
        with open(path, 'w', encoding='utf-8', newline='') as fh:
            fh.write('<?xml version="1.0"?>\n<config>\n\t<bool name="FavoritesFirst" value="true" />\n'
                     '\t<string name="gamecube.MonitorIndex" value="0" />\n</config>\n')
        return path

    def test_es_settings_roundtrip(self):
        with tempfile.TemporaryDirectory() as d:
            path = self._settings(d)
            before = open(path, encoding='utf-8').read()
            name = pm.es_game_key('gamecube', 'x\\1080° "Avalanche" & co.rvz', 'ratio')
            self.assertIsNone(pm.read_es_setting(path, name))
            pm.write_es_setting(path, name, '4/3')
            self.assertEqual(pm.read_es_setting(path, name), '4/3')
            txt = open(path, encoding='utf-8').read()
            self.assertIn('&quot;', txt); self.assertTrue(txt.rstrip().endswith('</config>'))
            import xml.etree.ElementTree as ET
            names = [e.get('name') for e in ET.parse(path).getroot()]
            self.assertIn(name, names); self.assertIn('gamecube.MonitorIndex', names)
            pm.write_es_setting(path, name, '16/9')          # replace, not duplicate
            self.assertEqual(open(path, encoding='utf-8').read().count('].ratio'), 1)
            pm.write_es_setting(path, name, None)            # remove
            self.assertEqual(open(path, encoding='utf-8').read(), before)
            self.assertEqual(open(path + '.bak-pausemenu', encoding='utf-8').read(), before)

    def test_es_settings_crlf_kept(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, 'es_settings.cfg')
            open(path, 'w', newline='').write('<?xml version="1.0"?>\r\n<config>\r\n\t<bool name="A" value="1" />\r\n</config>\r\n')
            pm.write_es_setting(path, 'ps2["g.iso"].ratio', '16:9')
            raw = open(path, 'rb').read()
            self.assertNotIn(b'\n', raw.replace(b'\r\n', b''))

    def test_resync_puts_back_dropped_keys_and_respects_user_change(self):
        with tempfile.TemporaryDirectory() as d:
            path = self._settings(d)
            a, b = 'gamecube["a.rvz"].ratio', 'ps2["b.iso"].ratio'
            store = {a: '4/3', b: '16:9'}
            pm.write_es_setting(path, b, 'Stretch')          # user changed b inside RetroBat
            store2, restored = pm.resync_es_settings(path, store)   # a was dropped by RetroBat
            self.assertEqual(restored, 1)
            self.assertEqual(store2, {a: '4/3'})
            self.assertEqual(pm.read_es_setting(path, a), '4/3')
            self.assertEqual(pm.read_es_setting(path, b), 'Stretch')
            self.assertEqual(pm.resync_es_settings(path, store2), (store2, 0))

    def test_store_roundtrip(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, 's.json')
            self.assertEqual(pm.load_store(p), {})
            pm.save_store(p, {'x["é"].ratio': '4/3'})
            self.assertEqual(pm.load_store(p), {'x["é"].ratio': '4/3'})

    def test_relaunch_game(self):
        calls = []
        r = pm.relaunch_game(lambda: calls.append('q'), lambda: calls.append('l') or True, 'ok', 'fail')
        self.assertEqual(calls, ['q', 'l']); self.assertEqual(r[0], 'ok')
        self.assertEqual(pm.relaunch_game(lambda: None, lambda: False, 'ok', 'fail')[:2], ('partial', 'fail'))

    def _menu(self, emulator, system, rom):
        import types
        root = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
        app = pm.PauseMenuApp.__new__(pm.PauseMenuApp)
        app.session = types.SimpleNamespace(root=root, emulator=emulator, core='', rom=rom,
                                            args={'system': system}, rom_base=os.path.splitext(os.path.basename(rom))[0])
        app.busy = False; app.view = 'main'; app.quit_armed = app.restart_armed = False
        app.status = ''; app.status_color = None; app.list_sel = 0
        app.redraw = lambda: None
        app.sel = [k for k, _ in pm.ITEMS].index('aspect')
        return app

    def test_menu_aspect_button_opens_list_for_standalone(self):
        if not os.path.exists(self.FEAT):
            self.skipTest('no es_features.cfg')
        app = self._menu('dolphin', 'gamecube', 'Q:\\R\\roms\\gamecube\\1080 Avalanche (US).rvz')
        app.activate()
        self.assertEqual(app.view, 'aspect', app.status)
        self.assertEqual(app.aspect_mode, 'standalone')
        self.assertEqual(app.aspect_name, 'gamecube["1080 Avalanche (US).rvz"].ratio')
        self.assertEqual([k for k, _, _ in app.aspect_choices], ['default', '16/9', '4/3', 'Stretched'])
        app2 = self._menu('vita3k', 'psvita', 'Q:\\R\\roms\\psvita\\x.vpk')
        app2.activate()
        self.assertEqual(app2.view, 'main')
        self.assertIn('does not support changing the aspect ratio', app2.status)

    def test_save_normal_path_uses_retroarch_slot_commands(self):
        with tempfile.TemporaryDirectory() as t:
            sd = os.path.join(t, 'libretro.snes9x'); os.makedirs(sd); base = 'Game'
            ra, st, th = self.fake_retroarch(sd, base, start_slot=0)       # RetroBat started it on slot 0
            k, msg, now = pm.ra_save_slot(ra, 0, 3, t, base, wait_s=3)
            self.assertEqual((k, msg, now), ('ok', 'Saved to slot 3.', 3))
            self.assertEqual(st['got'].count('STATE_SLOT_PLUS'), 3)
            self.assertEqual(open(os.path.join(sd, base + '.state3')).read(), 'NEW1')
            k, msg, now = pm.ra_save_slot(ra, now, 1, t, base, wait_s=3)
            self.assertEqual((k, now), ('ok', 1)); self.assertEqual(st['got'].count('STATE_SLOT_MINUS'), 2)
            # player changed slot with a RetroArch hotkey (menu doesn't know): safety net moves it
            st['slot'] = 5
            k, msg, now = pm.ra_save_slot(ra, 1, 4, t, base, wait_s=3)   # menu steps +3 -> RetroArch on 8
            self.assertEqual((k, msg, now), ('ok', 'Saved to slot 4.', 8))   # real slot learned
            self.assertEqual(open(os.path.join(sd, base + '.state4')).read(), 'NEW3')
            self.assertFalse(os.path.exists(os.path.join(sd, base + '.state8')))
            self.assertEqual(open(os.path.join(sd, base + '.state3')).read(), 'NEW1')
            k, msg, now = pm.ra_save_slot(ra, now, 6, t, base, wait_s=3)   # tracking right again
            self.assertEqual(now, 6); self.assertEqual(open(os.path.join(sd, base + '.state6')).read(), 'NEW4')
            ra.send('STOP'); th.join(2)

    def test_core_supports_states_real_info(self):
        root = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
        if not os.path.isdir(os.path.join(root, 'emulators', 'retroarch', 'info')):
            self.skipTest('no info folder')
        self.assertTrue(pm.core_supports_states(root, 'snes9x'))
        self.assertFalse(pm.core_supports_states(root, 'scummvm'))
        self.assertIsNone(pm.core_supports_states(root, 'no_such_core'))
        self.assertEqual(pm.RA_LAUNCH_SETTINGS['global.retroarch.state_slot'], '0')
        self.assertEqual(pm.RA_LAUNCH_SETTINGS['global.retroarch.network_cmd_enable'], 'true')

    # ---------------- filters ----------------
    ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))

    def test_shader_yml_and_driver(self):
        with tempfile.TemporaryDirectory() as t:
            p = os.path.join(t, 'r.yml')
            open(p, 'w').write('## X\ndefault:\n  # libretro\n  shader: crt/zfast-crt\n  shaderGL: a/b # c\nmodel2:\n  shader: disabled\n')
            y = pm.read_shader_yml(p)
            self.assertEqual(y['default'], {'shader': 'crt/zfast-crt', 'shaderGL': 'a/b'})
            self.assertEqual(y['model2'], {'shader': 'disabled'})
        self.assertEqual(pm.ra_shader_kind('"d3d11"'), ('shaders_slang', '.slangp', 'shader'))
        self.assertEqual(pm.ra_shader_kind('gl'), ('shaders_glsl', '.glslp', 'shaderGL'))

    def test_ra_filter_choices_real_files(self):
        if not os.path.isdir(os.path.join(self.ROOT, 'system', 'shaders', 'configs')):
            self.skipTest('no RetroBat shaders')
        ch = pm.ra_filter_choices(self.ROOT, 'snes', 'd3d11')
        keys = [k for k, _, _ in ch]
        for k in ('none', 'smooth', 'zfast', 'crt-royale', 'scanlines', 'curvature'):
            self.assertIn(k, keys)
        for k, label, path in ch:
            self.assertTrue(os.path.isfile(path), (k, path)); self.assertTrue(path.endswith('.slangp'))
        self.assertTrue(dict((k, p) for k, _, p in ch)['zfast'].replace('\\', '/').endswith('crt/zfast-crt.slangp'))

    def test_filter_settings_and_current(self):
        g = 'snes["Game (E).sfc"]'
        self.assertEqual(pm.filter_settings('snes', 'C:\\r\\Game (E).sfc', 'zfast'), {g + '.shaderset': 'zfast', g + '.smooth': '0'})
        self.assertEqual(pm.filter_settings('snes', 'C:\\r\\Game (E).sfc', 'smooth'), {g + '.shaderset': 'none', g + '.smooth': '1'})
        self.assertEqual(pm.filter_settings('snes', 'C:\\r\\Game (E).sfc', 'default'), {g + '.shaderset': None, g + '.smooth': None})
        with tempfile.TemporaryDirectory() as t:
            sp = os.path.join(t, 'es_settings.cfg')
            open(sp, 'w', newline='\r\n').write('<?xml version="1.0"?>\n<config>\n  <string name="global.shaderset" value="scanlines" />\n</config>\n')
            self.assertEqual(pm.current_filter(sp, 'snes', 'Game (E).sfc'), 'scanlines')
            pm.write_es_setting(sp, 'snes.smooth', '1')
            self.assertEqual(pm.current_filter(sp, 'snes', 'Game (E).sfc'), 'smooth')
            for n, v in pm.filter_settings('snes', 'Game (E).sfc', 'crt-royale').items():
                pm.write_es_setting(sp, n, v)
            self.assertEqual(pm.current_filter(sp, 'snes', 'Game (E).sfc'), 'crt-royale')

    def test_emulator_has_shaderset(self):
        if not os.path.exists(self.FEAT):
            self.skipTest('no es_features.cfg')
        self.assertTrue(pm.emulator_has_feature(self.FEAT, 'libretro', 'shaderset'))
        self.assertFalse(pm.emulator_has_feature(self.FEAT, 'vita3k', 'shaderset'))

    def _filter_root(self, t, driver='d3d11'):
        """Temp RetroBat root: real shaders/features, private es_settings + retroarch.cfg."""
        for d in (('system', 'shaders'), ('emulators', 'retroarch', 'shaders')):
            os.makedirs(os.path.join(t, *d[:-1]), exist_ok=True)
            os.symlink(os.path.join(self.ROOT, *d), os.path.join(t, *d))
        es = os.path.join(t, 'emulationstation', '.emulationstation'); os.makedirs(es)
        os.symlink(self.FEAT, os.path.join(es, 'es_features.cfg'))
        open(os.path.join(es, 'es_settings.cfg'), 'w', newline='\r\n').write('<?xml version="1.0"?>\n<config>\n</config>\n')
        open(os.path.join(t, 'emulators', 'retroarch', 'retroarch.cfg'), 'w').write(f'video_driver = "{driver}"\n')
        return os.path.join(es, 'es_settings.cfg')

    def _filter_app(self, t, emulator, system, rom):
        import types
        app = self._menu(emulator, system, rom)
        app.session.root = t; app.session.launcher = types.SimpleNamespace(pid=4242)
        app.session.resume = lambda: None
        app.sel = [k for k, _ in pm.ITEMS].index('filters')
        app.es_store = {}; app.store_path = os.path.join(t, 'store.json'); app.es_mtime = 1
        app.sent = []; app.ra = types.SimpleNamespace(send=app.sent.append)
        app.closed = []; app.request_close = lambda: app.closed.append(1)
        app.relaunched = []; app._start_relaunch = lambda what, job: app.relaunched.append(what)
        return app

    def test_menu_filters_retroarch_live(self):
        if not os.path.isdir(os.path.join(self.ROOT, 'system', 'shaders', 'configs')) or not os.path.exists(self.FEAT):
            self.skipTest('no RetroBat files')
        with tempfile.TemporaryDirectory() as t:
            sp = self._filter_root(t)
            app = self._filter_app(t, 'libretro', 'snes', 'Q:\\R\\roms\\snes\\Game (E).sfc')
            app.activate()
            self.assertEqual((app.view, app.list_kind, app.filter_mode), ('aspect', 'filters', 'retroarch'), app.status)
            self.assertEqual(app.aspect_current, 'default')
            app.list_sel = [k for k, _, _ in app.aspect_choices].index('zfast')
            app.activate()
            self.assertEqual(len(app.sent), 1)
            self.assertTrue(app.sent[0].startswith('SET_SHADER ') and app.sent[0].endswith('zfast-crt.slangp'), app.sent)
            self.assertTrue(os.path.isfile(app.sent[0][len('SET_SHADER '):]))
            self.assertEqual(app.closed, [1])
            self.assertEqual(pm.read_es_setting(sp, 'snes["Game (E).sfc"].shaderset'), 'zfast')
            self.assertEqual(app.es_store['snes["Game (E).sfc"].shaderset'], 'zfast')
            app.view = 'main'; app.activate()                  # reopen: remembers what is on now
            self.assertEqual(app.aspect_current, 'zfast')
            app.list_sel = 0; app.activate()                   # back to RetroBat default (no global set) -> off
            self.assertTrue(app.sent[-1].endswith('nearest.slangp'), app.sent[-1])
            self.assertIsNone(pm.read_es_setting(sp, 'snes["Game (E).sfc"].shaderset'))

    def test_menu_aspect_retroarch_uses_retrobat_ratio(self):
        if not os.path.exists(self.FEAT):
            self.skipTest('no es_features.cfg')
        with tempfile.TemporaryDirectory() as t:
            sp = self._filter_root(t)
            app = self._filter_app(t, 'libretro', 'snes', 'Q:\\R\\roms\\snes\\Animaniacs (USA).smc')
            app.sel = [k for k, _ in pm.ITEMS].index('aspect'); app.ra_slot = 0
            app.session.saves_dir = t
            app.activate()
            self.assertEqual((app.view, app.aspect_mode), ('aspect', 'retroarch'), app.status)
            self.assertEqual(app.aspect_name, 'snes["Animaniacs (USA).smc"].ratio')
            self.assertEqual([k for k, _, _ in app.aspect_choices], ['default', 'core', '4/3', '16/9', '8/7', 'squarepixel', 'full'])
            jobs = []; app._start_relaunch = lambda what, job: jobs.append((what, job))
            app.list_sel = 3; app.activate()                     # 16:9
            self.assertEqual(jobs[0][0], 'aspect')
            calls = []
            orig = pm.apply_aspect_retroarch
            pm.apply_aspect_retroarch = lambda ra, slot, sd, rb, apply_setting, label, **k: (apply_setting(), calls.append(label))
            try:
                jobs[0][1]()
            finally:
                pm.apply_aspect_retroarch = orig
            self.assertEqual(calls, ['16:9'])
            self.assertEqual(pm.read_es_setting(sp, 'snes["Animaniacs (USA).smc"].ratio'), '16/9')
            self.assertEqual(app.es_store['snes["Animaniacs (USA).smc"].ratio'], '16/9')
        self.assertEqual(pm.RA_LAUNCH_SETTINGS['global.retroarch.video_shader_enable'], 'true')

    def test_menu_filters_standalone_and_unsupported(self):
        if not os.path.isdir(os.path.join(self.ROOT, 'system', 'shaders', 'configs')) or not os.path.exists(self.FEAT):
            self.skipTest('no RetroBat files')
        with tempfile.TemporaryDirectory() as t:
            sp = self._filter_root(t)
            app = self._filter_app(t, 'supermodel', 'model3', 'Q:\\R\\roms\\model3\\scud.zip')
            app.activate()
            self.assertEqual(app.filter_mode, 'standalone', app.status)
            app.list_sel = [k for k, _, _ in app.aspect_choices].index('scanlines')
            app.activate()
            self.assertEqual(app.relaunched, []); self.assertIn('Press A again', app.status)
            app.activate()
            self.assertEqual(app.relaunched, ['filters']); self.assertEqual(app.sent, [])
            self.assertEqual(pm.read_es_setting(sp, 'model3["scud.zip"].shaderset'), 'scanlines')
            app2 = self._filter_app(t, 'vita3k', 'psvita', 'Q:\\R\\roms\\psvita\\x.vpk')
            app2.activate()
            self.assertEqual(app2.view, 'main'); self.assertIn('does not support filters', app2.status)

    # ---------------- standalone save states ----------------
    def fake_pcsx2(self, sdir, serial='SLUS-20946', crc='1A2B3C4D'):
        """TCP server speaking PCSX2's PINE protocol; SAVE writes a .p2s zip with Screenshot.png."""
        import struct, zipfile
        srv = socket.socket(); srv.bind(('127.0.0.1', 0)); srv.listen(4)
        st = {'got': [], 'stop': False}

        def reply(code, data=b''):
            return struct.pack('<IB', 5 + len(data), code) + data

        def handle(c):
            with c:
                while True:
                    head = c.recv(4)
                    if len(head) < 4:
                        return
                    size = struct.unpack('<I', head)[0]
                    body = b''
                    while len(body) < size - 4:
                        body += c.recv(size - 4 - len(body))
                    op, arg = body[0], body[1:]
                    st['got'].append((op, arg))
                    if op == 0x0C:
                        t = serial.encode() + b'\0'; c.sendall(reply(0, struct.pack('<I', len(t)) + t))
                    elif op == 0x09:
                        def w(slot=arg[0]):
                            time.sleep(0.3)
                            f = os.path.join(sdir, f'{serial} ({crc}).{slot:02d}.p2s')
                            with zipfile.ZipFile(f, 'w') as z:
                                z.writestr('Screenshot.png', b'PNGDATA%d' % slot); z.writestr('eeMemory.bin', b'x')
                        threading.Thread(target=w).start(); c.sendall(reply(0))
                    elif op == 0x0A:
                        c.sendall(reply(0))
                    else:
                        c.sendall(reply(0xFF))

        def loop():
            srv.settimeout(0.2)
            while not st['stop']:
                try:
                    c, _ = srv.accept()
                except OSError:
                    continue
                threading.Thread(target=handle, args=(c,), daemon=True).start()
            srv.close()
        th = threading.Thread(target=loop, daemon=True); th.start()
        return srv.getsockname()[1], st

    def _pcsx2_dir(self, t, pine_on='false'):
        os.makedirs(os.path.join(t, 'inis')); os.makedirs(os.path.join(t, 'sstates'))
        open(os.path.join(t, 'inis', 'PCSX2.ini'), 'w', newline='\r\n').write(
            '[UI]\nSettingsVersion = 1\n\n[Folders]\nSavestates = sstates\n\n[EmuCore]\nCdvdVerboseReads = false\n'
            f'EnablePINE = {pine_on}\nPINESlot = 28011\n\n[Hotkeys]\nSaveStateToSlot = XInput-0/Back & XInput-0/X\n')
        return t

    def test_ini_set_keeps_other_lines(self):
        with tempfile.TemporaryDirectory() as t:
            d = self._pcsx2_dir(t)
            ini = os.path.join(d, 'inis', 'PCSX2.ini'); before = open(ini, newline='').read()
            self.assertTrue(pm.ensure_pcsx2_pine(d))
            after = open(ini, newline='').read()
            self.assertEqual(after, before.replace('EnablePINE = false', 'EnablePINE = true'))
            self.assertFalse(pm.ensure_pcsx2_pine(d))                  # already on: nothing written
            self.assertEqual(open(ini + '.bak-pausemenu', newline='').read(), before)
            self.assertTrue(pm.ini_set(ini, 'NewSec', 'A', '1')); self.assertEqual(pm.ini_get(ini, 'NewSec', 'A'), '1')
            self.assertEqual(pm.ini_get(ini, 'Hotkeys', 'SaveStateToSlot'), 'XInput-0/Back & XInput-0/X')

    def test_pcsx2_save_load_over_pine(self):
        with tempfile.TemporaryDirectory() as t:
            d = self._pcsx2_dir(t, 'true')
            port, st = self.fake_pcsx2(os.path.join(d, 'sstates'))
            old_thumbs = pm.THUMB_DIR; pm.THUMB_DIR = pm.Path(t) / 'thumbs'
            try:
                ps = pm.Pcsx2States(d, pine=pm.Pine(port))
                self.assertIsNone(ps.ready()); self.assertEqual(ps.serial, 'SLUS-20946')
                self.assertEqual(ps.list(), [])
                self.assertEqual(ps.load(3), ('error', 'Slot 3 is empty.'))
                self.assertEqual(ps.save(3, wait_s=5), ('ok', 'Saved to slot 3.'))
                self.assertIn((0x09, bytes([3])), st['got'])
                cards = ps.list(); self.assertEqual([c['slot'] for c in cards], [3])
                self.assertEqual(open(cards[0]['thumb'], 'rb').read(), b'PNGDATA3')   # PCSX2's own screenshot
                self.assertEqual(ps.save(1, wait_s=5)[0], 'ok')
                self.assertEqual(pm.free_or_oldest_slot(ps.list()), 2)
                self.assertEqual(ps.load(3), ('ok', 'Loaded slot 3.')); self.assertIn((0x0A, bytes([3])), st['got'])
            finally:
                pm.THUMB_DIR = old_thumbs; st['stop'] = True
        with tempfile.TemporaryDirectory() as t:                         # PINE off -> switched on, clear message
            d = self._pcsx2_dir(t, 'false')
            s0 = socket.socket(); s0.bind(('127.0.0.1', 0)); free = s0.getsockname()[1]; s0.close()
            msg = pm.Pcsx2States(d, pine=pm.Pine(free, timeout=0.5)).ready()
            self.assertIn('switched on now', msg)
            self.assertEqual(pm.ini_get(os.path.join(d, 'inis', 'PCSX2.ini'), 'EmuCore', 'EnablePINE'), 'true')

    def test_disc_game_id(self):
        with tempfile.TemporaryDirectory() as t:
            def mk(name, data):
                p = os.path.join(t, name); open(p, 'wb').write(data); return p
            self.assertEqual(pm.disc_game_id(mk('a.iso', b'GALE01' + b'\0' * 100)), 'GALE01')
            self.assertEqual(pm.disc_game_id(mk('b.rvz', b'RVZ\x01' + b'\0' * 0x54 + b'RMCE01' + b'\0' * 64)), 'RMCE01')
            self.assertEqual(pm.disc_game_id(mk('c.wbfs', b'WBFS' + b'\0' * 0x1FC + b'SF8E01' + b'\0' * 64)), 'SF8E01')
            open(os.path.join(t, 'g.m3u'), 'w').write('#x\na.iso\n')
            self.assertEqual(pm.disc_game_id(os.path.join(t, 'g.m3u')), 'GALE01')
            self.assertIsNone(pm.disc_game_id(mk('d.iso', b'\xff' * 100)))
        real = os.path.join(self.ROOT, 'roms', 'gamecube', '1080 Avalanche (US).rvz')
        if os.path.exists(real):
            self.assertEqual(pm.disc_game_id(real), 'GTEE01')

    def fake_dolphin(self, emu_dir, gid='GTEE01', start_slot=4, ignore_keys=False):
        """Behaves like Dolphin: F7/F6 change the selected slot (1..10, wrapping) and write QT.ini;
        F2 saves the selected slot, F4 loads it."""
        sd = os.path.join(emu_dir, 'User', 'StateSaves'); os.makedirs(sd, exist_ok=True)
        cfg = os.path.join(emu_dir, 'User', 'Config'); os.makedirs(cfg, exist_ok=True)
        st = {'slot': start_slot, 'loaded': [], 'keys': []}
        qt = os.path.join(cfg, 'QT.ini')

        def write_qt():
            open(qt, 'w').write(f'[Emulation]\nStateSlot={st["slot"]}\n')
        write_qt()

        def press(vk, scan):
            st['keys'].append(vk)
            if ignore_keys and vk in (0x76, 0x75):
                return
            if vk == 0x76:
                st['slot'] = 1 if st['slot'] >= 10 else st['slot'] + 1; write_qt()
            elif vk == 0x75:
                st['slot'] = 10 if st['slot'] <= 1 else st['slot'] - 1; write_qt()
            elif vk == 0x71:
                n = st['slot']
                threading.Timer(0.2, lambda: open(os.path.join(sd, f'{gid}.s{n:02d}'), 'w').write('STATE%d' % n)).start()
            elif vk == 0x73:
                st['loaded'].append(st['slot'])
        return press, st

    def test_dolphin_save_load_slots(self):
        with tempfile.TemporaryDirectory() as t:
            rom = os.path.join(t, 'game.iso'); open(rom, 'wb').write(b'GTEE01' + b'\0' * 64)
            press, st = self.fake_dolphin(t, start_slot=9)
            old_thumbs = pm.THUMB_DIR; pm.THUMB_DIR = pm.Path(t) / 'thumbs'
            try:
                from PIL import Image
                shot = Image.new('RGB', (1920, 1080), (200, 10, 10))
                ds = pm.DolphinStates(t, rom, press)
                self.assertEqual((ds.game_id, ds.slot), ('GTEE01', 9))
                self.assertEqual(ds.save(2, shot, wait_s=5), ('ok', 'Saved to slot 2.'))   # 9 -> 10 -> 1 -> 2 (wraps)
                self.assertEqual(st['keys'][:4], [0x76, 0x76, 0x76, 0x71])
                cards = ds.list(); self.assertEqual([c['slot'] for c in cards], [2])
                self.assertTrue(cards[0]['thumb'] and os.path.exists(cards[0]['thumb']))
                self.assertEqual(ds.save(10, None, wait_s=5)[0], 'ok')                  # 2 -> 1 -> 10 backwards
                self.assertEqual(st['keys'][4:7], [0x75, 0x75, 0x71])
                self.assertEqual(ds.load(5), ('error', 'Slot 5 is empty.'))
                self.assertEqual(ds.load(2), ('ok', 'Loaded slot 2.')); self.assertEqual(st['loaded'], [2])
                st['slot'] = 7; open(ds.qt_ini, 'w').write('[Emulation]\nStateSlot=7\n')  # player used pad hotkeys
                self.assertEqual(ds.load(10), ('ok', 'Loaded slot 10.')); self.assertEqual(st['loaded'], [2, 10])
            finally:
                pm.THUMB_DIR = old_thumbs
        with tempfile.TemporaryDirectory() as t:                     # Dolphin ignores slot keys (no focus)
            rom = os.path.join(t, 'game.iso'); open(rom, 'wb').write(b'GTEE01' + b'\0' * 64)
            press, st = self.fake_dolphin(t, start_slot=4, ignore_keys=True)
            ds = pm.DolphinStates(t, rom, press)
            k, msg = ds.save(6, None, wait_s=5)
            self.assertEqual(k, 'ok'); self.assertIn('slot 4', msg)        # told the truth about where it went
            self.assertEqual(ds.load(4), ('ok', 'Loaded slot 4.'))         # already on 4: no slot keys needed
            open(os.path.join(t, 'User', 'StateSaves', 'GTEE01.s06'), 'w').write('x')
            self.assertEqual(ds.load(6), ('error', "Dolphin didn't switch slot - nothing loaded."))
            self.assertEqual(st['loaded'], [4])                              # never loaded the wrong slot

    def test_standalone_filters_follow_retrobat(self):
        if not os.path.isdir(os.path.join(self.ROOT, 'system', 'shaders', 'configs')):
            self.skipTest('no RetroBat shaders')
        x = [k for k, _, _ in pm.standalone_filter_choices(self.ROOT, 'xbox', 'xemu')]
        self.assertIn('ntsc', x); self.assertNotIn('crt-royale', x)          # royale has no xemu ReShade entry
        self.assertEqual(pm.standalone_filter_choices(self.ROOT, 'gamecube', 'dolphin'), [])
        self.assertEqual(pm.standalone_shader({'default': {'xemu': 'A@a.fx'}, 'model2': {'xemu': 'disabled'}}, 'model2', 'xemu'), None)
        self.assertEqual(pm.standalone_shader({'default': {'xemu': 'A@a.fx', 'shader': 'crt/x'}}, 'xbox', 'xemu'), 'A@a.fx')
        with tempfile.TemporaryDirectory() as t:
            lp = os.path.join(t, 'ra.log'); open(lp, 'w').write('[INFO] old\n')
            start = os.path.getsize(lp)
            threading.Timer(0.3, lambda: open(lp, 'a').write('[INFO] [Shaders] Applying shader: "x.slangp".\n')).start()
            self.assertEqual(pm.ra_shader_result(lp, start, wait_s=3), 'ok')
            self.assertIsNone(pm.ra_shader_result(lp, os.path.getsize(lp), wait_s=0.5))

    def test_restore_settings_after_retrobat_rewrite(self):
        import xml.etree.ElementTree as ET
        with tempfile.TemporaryDirectory() as t:
            sp = os.path.join(t, 'es_settings.cfg'); store = os.path.join(t, 'es_overrides.json')
            open(sp, 'w', newline='\r\n').write('<?xml version="1.0"?>\n<config>\n  <string name="LastSystem" value="xbox" />\n</config>\n')
            game = 'xbox["007 Agent Under Fire.iso"].shaderset'
            pm.save_store(store, {game: 'curvature', 'global.retroarch.video_shader_enable': 'true',
                                  'snes["A.smc"].ratio': '16/9'})
            pm.write_es_setting(sp, 'snes["A.smc"].ratio', '4/3')        # user changed it in RetroBat: theirs stays
            self.assertEqual(pm.restore_settings(store, sp), 2)
            self.assertEqual(pm.read_es_setting(sp, game), 'curvature')
            self.assertEqual(pm.read_es_setting(sp, 'snes["A.smc"].ratio'), '4/3')
            ET.parse(sp)                                                   # still valid XML for RetroBat
            self.assertEqual(pm.restore_settings(store, sp), 0)          # nothing missing: file untouched
        bat = os.path.join(self.ROOT, 'emulationstation', '.emulationstation', 'scripts', 'game-start',
                           'pausemenu-settings-wait.bat')
        if os.path.exists(bat):
            body = open(bat).read()
            self.assertIn('--restore-settings', body)
            self.assertTrue(os.path.splitext(os.path.basename(bat))[0].endswith('-wait'))   # RetroBat waits for it

    def test_save_messages_are_final(self):
        self.assertEqual(pm.save_support('pcsx2'), 'standalone'); self.assertEqual(pm.save_support('dolphin'), 'standalone')
        self.assertEqual(pm.feature_message('save', 'cemu'), 'Cemu does not support save states.')
        self.assertIn('Snapshots menu', pm.feature_message('load', 'xemu'))
        self.assertEqual(pm.feature_message('save', 'demul'), "Demul can't save or load states from this menu.")
        src = open(pm.__file__, encoding='utf-8').read().lower()
        self.assertNotIn('next update', src); self.assertNotIn('later update', src)

    def test_menu_standalone_save_flow(self):
        import types
        app = self._menu('pcsx2', 'ps2', 'Q:\\R\\roms\\ps2\\Game.chd')
        app.sel = [k for k, _ in pm.ITEMS].index('save')
        app.session.launcher = types.SimpleNamespace(pid=7)
        calls = []
        app.session.resume = lambda: calls.append('resume'); app.session.suspend = lambda: calls.append('suspend')
        app.menu_open = True; app.cards = []; app.overwrite_armed = None
        fake = types.SimpleNamespace(name='PCSX2', dir='x', ready=lambda: None,
                                     list=lambda: [{'slot': 1, 'path': 'p', 'mtime': 5, 'thumb': None}])
        app._states, app._states_pid = fake, 7
        app.activate()
        self.assertEqual(app.view, 'save', app.status)
        self.assertEqual([c.get('slot') for c in app.cards], [None, 1])         # "new" card + slot 1
        self.assertEqual(calls, ['resume', 'suspend'])                          # resumed only to ask PCSX2
        ran = []; app.run_standalone = lambda what, slot: ran.append((what, slot))
        app.grid_sel = 0; app.grid_activate()
        self.assertEqual(ran, [('save', 2)])                                    # first free slot
        fake.ready = lambda: 'PCSX2 isn\'t running a game right now.'
        app.view = 'main'; app.activate()
        self.assertEqual(app.view, 'main'); self.assertIn("isn't running", app.status)
        app2 = self._menu('cemu', 'wiiu', 'Q:\\R\\roms\\wiiu\\x.wua')
        app2.sel = [k for k, _ in pm.ITEMS].index('save'); app2.activate()
        self.assertEqual(app2.status, 'Cemu does not support save states.')
    
if __name__ == '__main__':
    unittest.main(verbosity=2)
