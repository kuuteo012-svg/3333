"""Offline regression test. No real browser, network, CAPTCHA or submissions."""
import asyncio
import ast
import os
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from collections import Counter

import browser_engine as engine
from browser_site_profiles import get_site_profile

DOMAIN = 'xx88code.com'
URL = 'https://xx88code.com/'
A, B = 'hugolan0123', 'anmi00'


def fake_token(n):
    return f'synthetic-test-token-{n}-' + 'x' * 60


class FakePage:
    def __init__(self, username, window, token='', url=URL):
        self.username, self.window, self.token, self.url = username, window, token, url
        self.closed = False
        self.token_reads = 0

    def is_closed(self):
        return self.closed

    async def evaluate(self, script, *args):
        if script == engine._READ_TURNSTILE_STATE_JS:
            self.token_reads += 1
            return {'hasWidget': True, 'token': self.token}
        return self.username


class FourPanelTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.pages = [FakePage(A, 1), FakePage(B, 1),
                      FakePage(A, 2, fake_token(3)), FakePage(B, 2, fake_token(4))]
        self.outsiders = [FakePage('Toansien', 1), FakePage('ola12', 2), FakePage(A, 2)]
        self.context = SimpleNamespace(pages=[self.outsiders[0], *self.pages, *self.outsiders[1:]],
                                       new_page=AsyncMock(side_effect=AssertionError('must reuse existing tabs')))
        self.pool = engine.TabPool(max_per_domain=4, per_domain_overrides={DOMAIN: 4})
        for mock in (
            patch.dict(os.environ, {'SAME_ACCOUNT_PARALLEL_TABS': 'true'}),
            patch.object(engine, 'get_or_launch_browser_context', AsyncMock(return_value=self.context)),
            patch.object(engine, '_setup_page_performance', AsyncMock()),
            patch.object(engine.Config, 'TAB_POOL_SIZE', 4),
            patch.object(engine.Config, 'MAX_TAB_PER_DOMAIN_CAP', 5),
            patch.object(engine.Config, 'TAB_ACQUIRE_WAIT_SECONDS', 0),
            patch.object(engine.Config, 'AUTO_OPEN_MISSING_TABS', True),
            patch.object(engine.Config, 'TAB_ACQUIRE_PROBE_CLOUDFLARE', False, create=True),
            patch.object(engine, '_direct_inpage_api_enabled', return_value=True),
            patch.object(engine, '_tab_pool', self.pool),
        ):
            mock.start(); self.addCleanup(mock.stop)

    async def init_pool(self):
        await self.pool.init({DOMAIN: URL}, {DOMAIN: [A, B, 'ola12']})
        entries = self.pool._domains[DOMAIN]
        self.assertEqual(len(entries), 4)
        self.assertEqual({e['page'] for e in entries}, set(self.pages))
        self.assertEqual(Counter(e['prefilled'] for e in entries), {A: 2, B: 2})
        self.assertEqual(Counter(e['page'].window for e in entries), {1: 2, 2: 2})
        return entries

    async def test_init_refresh_and_account_cap(self):
        await self.init_pool()
        names = await self.pool.refresh_open_pages(DOMAIN, URL, [A, B, 'ola12'])
        self.assertEqual(Counter(names), {A: 2, B: 2})
        for name in ('Toansien', 'ola12'):
            with self.assertRaises(RuntimeError):
                await self.pool.acquire(DOMAIN, name)
        self.context.new_page.assert_not_awaited()
        self.assertFalse(any(p.closed for p in self.context.pages))

    async def test_refresh_adds_second_window_and_drops_closed_page(self):
        self.context.pages = self.pages[:2]
        await self.pool.init({DOMAIN: URL}, {DOMAIN: [A, B]})
        self.assertEqual(len(self.pool._domains[DOMAIN]), 2)
        self.context.pages.extend(self.pages[2:])
        self.assertEqual(Counter(await self.pool.refresh_open_pages(DOMAIN, URL, [A, B])), {A: 2, B: 2})
        self.pages[2].closed = True
        self.assertEqual(Counter(await self.pool.refresh_open_pages(DOMAIN, URL, [A, B])), {A: 1, B: 2})

    async def test_dom_ready_and_consumed_cache_not_preferred(self):
        entries = await self.init_pool()
        cold = next(e for e in entries if e['page'] is self.pages[0])
        cold['cached_token'] = fake_token(1)
        cold['token_seen_at'] = time.monotonic()
        cold['consumed_tokens'] = {fake_token(1)[:48]}
        cold['page'].token = fake_token(1)
        result = await self.pool.acquire(DOMAIN, A)
        self.assertIs(result[1], self.pages[2])
        self.assertGreater(self.pages[2].token_reads, 0)

    async def test_cached_ready_and_expired_cache_not_preferred(self):
        entries = await self.init_pool()
        cold, ready = [next(e for e in entries if e['page'] is p) for p in (self.pages[0], self.pages[2])]
        cold.update(cached_token=fake_token(1), last_token=fake_token(1)[:48], token_seen_at=time.monotonic()-250)
        cold['page'].token = fake_token(1)
        ready.update(cached_token=fake_token(3), last_token=fake_token(3)[:48], token_seen_at=time.monotonic())
        self.assertIs((await self.pool.acquire(DOMAIN, A))[1], self.pages[2])

    async def test_four_concurrent_acquires_have_unique_panels(self):
        await self.init_pool()
        results = await asyncio.gather(*(self.pool.acquire(DOMAIN, name) for name in (A, B, A, B)))
        self.assertEqual(len({id(r[1]) for r in results}), 4)
        self.assertEqual(Counter(r[1].username for r in results), {A: 2, B: 2})
        self.assertEqual(Counter(r[1].window for r in results), {1: 2, 2: 2})
        self.assertTrue(all(r[0]['reserved'] for r in results))
        with self.assertRaisesRegex(RuntimeError, 'No available non-blocked tab'):
            await self.pool.acquire(DOMAIN, A)
        for e, _, _ in results:
            e['reserved'] = False
        self.assertEqual(engine.get_account_panel_count(DOMAIN, A), 2)
        self.assertEqual(engine.get_account_panel_count(DOMAIN, B), 2)
        self.context.new_page.assert_not_awaited()

    async def test_preload_builds_four_slots_for_two_accounts(self):
        with patch.object(engine, '_check_edge_cdp_port_reachable_async', AsyncMock(return_value=True)):
            await engine.preload_browsers_and_accounts([
                {'key': f'{DOMAIN}|{name}', 'domain': DOMAIN, 'target_url': URL,
                 'accounts': [{'username': name}]} for name in (A, B)
            ])
        self.assertEqual(engine._tab_pool._max_for(DOMAIN), 4)
        self.assertEqual(len(engine._tab_pool._domains[DOMAIN]), 4)

    async def test_flag_off_keeps_two_panels(self):
        with patch.dict(os.environ, {'SAME_ACCOUNT_PARALLEL_TABS': 'false'}):
            await self.pool.init({DOMAIN: URL}, {DOMAIN: [A, B, 'ola12']})
            self.assertEqual(Counter(e['prefilled'] for e in self.pool._domains[DOMAIN]), {A: 1, B: 1})

    async def test_keepalive_visits_all_four_registered_panels(self):
        await self.init_pool()
        for n, page in enumerate(self.pages):
            page.token = fake_token(n)
        original_sleep = asyncio.sleep
        sleeps = 0
        async def one_pass(_delay, *args, **kwargs):
            nonlocal sleeps
            sleeps += 1
            if sleeps > 1:
                engine.bot_state.is_running = False
            await original_sleep(0)
        with (patch.object(engine.bot_state, 'is_running', True),
              patch.object(engine._tab_awake, 'keepalive_enabled', return_value=True),
              patch.object(engine._tab_awake, 'keepalive_domains', return_value=set()),
              patch.object(engine._tab_awake, 'awake_page', AsyncMock()) as awake,
              patch.object(engine._tab_awake, 'prune_closed'),
              patch.object(engine.asyncio, 'sleep', side_effect=one_pass)):
            await engine.tab_keepalive_loop()
            self.assertEqual(awake.await_count, 4)
        self.assertTrue(all(engine.TabPool._has_fresh_cached_token(e) for e in self.pool._domains[DOMAIN]))

    async def test_worker_policy_and_reservations_from_actual_source(self):
        # Isolate scheduler functions from the actual file so this offline test
        # does not import the Telegram/OCR runtime or touch a Telegram session.
        tree = ast.parse(Path(__file__).with_name('main_script.py').read_text(encoding='utf-8'))
        names = {'_same_account_parallel_enabled', '_parallel_panel_domain',
                 '_configured_accounts_for_domain', '_account_panel_capacity',
                 '_account_reservation_available', '_reserve_account', '_release_account_reservation',
                 '_get_next_available_account', '_domain_slot_limit', 'get_domain_semaphore',
                 '_ensure_domain_workers', 'start_domain_workers', '_accounts_for_open_pages'}
        module = ast.Module(body=[n for n in tree.body if getattr(n, 'name', None) in names], type_ignores=[])
        state = SimpleNamespace(_parallel_account_reservations={}, _inflight_accounts=set(),
                                _account_last_dispatch={}, _domain_account_cursor={}, bg_tasks=set())
        log = SimpleNamespace(info=lambda *a, **kw: None, warning=lambda *a, **kw: None, debug=lambda *a, **kw: None)
        configured = [{'username': name, 'priority': i} for i, name in enumerate((A, B, 'ola12'), 1)]
        async def fake_worker(*args):
            await asyncio.Event().wait()
        env = dict(asyncio=asyncio, os=os, time=time, Config=engine.Config, browser_engine=engine,
                   get_site_profile=get_site_profile, bot_state=state, logger=log,
                   get_effective_domain_accounts=lambda d: configured, _domain_accounts={},
                   _domain_semaphores={}, _domain_workers={}, domain_code_worker=fake_worker,
                   normalize_domain=lambda u: DOMAIN, _account_rotation_locks={}, _systems=None,
                   _refresh_daily_state=lambda: None, _today_str=lambda: 'test',
                   _is_account_done_today=lambda *a: False,
                   _prefilled_accounts_for=lambda d: [A.lower(), B.lower()], _TOKEN_REGEN_SECONDS=8.0)
        exec(compile(module, 'main_script.py', 'exec'), env)
        await self.init_pool()
        selected = env['_configured_accounts_for_domain'](DOMAIN)
        self.assertEqual([a['username'] for a in selected], [A, B])
        env['_domain_accounts'][DOMAIN] = selected
        _, panels = await env['_accounts_for_open_pages'](DOMAIN, URL)
        self.assertEqual(panels, 4)
        self.assertEqual(env['_domain_slot_limit'](DOMAIN), 4)
        self.assertEqual(env['get_domain_semaphore'](DOMAIN)._value, 4)
        self.assertEqual(env['_ensure_domain_workers'](DOMAIN, URL, panels), 4)
        self.assertEqual(len(env['_domain_workers'][DOMAIN]), 4)
        assignments = await asyncio.gather(*(env['_get_next_available_account'](DOMAIN, selected) for _ in range(4)))
        self.assertEqual(Counter(a['username'] for a in assignments), {A: 2, B: 2})
        self.assertIsNone(await env['_get_next_available_account'](DOMAIN, selected))
        for a in assignments:
            env['_release_account_reservation'](DOMAIN, a['username'])
        self.assertEqual(state._parallel_account_reservations, {})
        for task in state.bg_tasks:
            task.cancel()
        await asyncio.gather(*state.bg_tasks, return_exceptions=True)


if __name__ == '__main__':
    unittest.main(verbosity=2)
