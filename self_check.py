from __future__ import annotations

import ast
import compileall
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent

V37_RUNTIME_FILES = {
    'browser_adapter.py', 'browser_engine.py', 'browser_site_profiles.py',
    'code_validator.py', 'config.py', 'dashboard.py', 'database.py', 'durable_inbox.py',
    'features.py', 'freshness.py', 'image_code_extractor.py',
    'logger_setup.py', 'main_script.py', 'media_download_manager.py', 'media_helpers.py',
    'monitoring.py', 'ocr_pipeline.py', 'queue_manager.py', 'requirements.txt',
    'run.bat', 'bot_launcher.py', 'run_edge_preflight.bat', 'instance_guard.py', 'setup.bat', 'submission_outcomes.py', 'tab_awake.py',
    'tampermonkey_bridge.py', 'tg_ingest.py', 'timing.py', 'url_fallback.py', 'rx_diagnostics.py', 'push_notifications.py', 'spoiler_latency.py', 'rx_diagnostics.py', 'channel_recovery.py',
}

REQUIRED_SYMBOLS = {
    'monitoring.py': {'HealthMonitor', 'PerformanceMonitor'},
    'media_download_manager.py': {'MediaDownloadManager'},
    'durable_inbox.py': {'DurableInbox'},
    'queue_manager.py': {'QueueManager'},
    'features.py': {'GracefulShutdownHandler', 'CommandRegistry'},
    'tg_ingest.py': {'TelegramReceiver', 'TelethonAdapter'},
    'rx_diagnostics.py': {'LoopDiagnostics', 'RawUpdateStats', 'lag_summary'},
    'browser_engine.py': {'TabPool', 'BrowserState', 'tab_keepalive_loop', 'prewarm_domain_tabs_nowait'},
    'tab_awake.py': {'awake_page', 'hop_until'},
    'database.py': {'CodeDatabase'},
    'image_code_extractor.py': {'ImageCodeExtractor'},
    'ocr_pipeline.py': {'MediaOCRService', 'OCRPipelineSettings'},
    'code_validator.py': {'CodeValidator'},
    'tampermonkey_bridge.py': {
        'TampermonkeyBridge', 'start_tampermonkey_bridge',
        'stop_tampermonkey_bridge', 'is_tampermonkey_bridge_domain',
    },
    'url_fallback.py': {
        'fallback_urls', 'host_path', 'resolve_active_url',
        'candidate_urls', 'mark_active', 'is_fallback_page',
        'extract_candidate_entries', 'extract_candidate_urls', 'learn_candidate', 'learn_from_text',
        'validate_page_fingerprint', 'goto_candidate_urls',
    },
    'cskh_code_parser.py': {'extract_cskh_codes', 'extract_cskh_tail9_codes'},
}

_COMPILE_EXCLUDE_RE = re.compile(
    r'[\\/](?:\.venv312|venv|\.git|__pycache__|backups|edge_bot_profile|logs|data)[\\/]'
)


def top_symbols(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding='utf-8'))
    return {
        node.name for node in tree.body
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
    }


def main() -> None:
    missing_files = sorted(name for name in V37_RUNTIME_FILES if not (ROOT / name).exists())
    assert not missing_files, f'missing runtime files: {missing_files}'

    has_env = (ROOT / '.env').exists() or (ROOT / '.env.example').exists()
    assert has_env, 'missing both .env and .env.example'

    for file_name, symbols in REQUIRED_SYMBOLS.items():
        have = top_symbols(ROOT / file_name)
        missing = symbols - have
        assert not missing, f'{file_name} missing symbols: {sorted(missing)}'

    main_src = (ROOT / 'main_script.py').read_text(encoding='utf-8')
    browser_src = (ROOT / 'browser_engine.py').read_text(encoding='utf-8')
    durable_src = (ROOT / 'durable_inbox.py').read_text(encoding='utf-8')
    config_src = (ROOT / 'config.py').read_text(encoding='utf-8')

    assert 'MAX_CONCURRENT_SUBMITS_PER_DOMAIN' in config_src
    assert 'OCR_STREAMING_ENABLED' in config_src
    assert 'DOMAIN_FALLBACK_URLS' in config_src
    assert '_dispatch_streaming_ocr_codes' in main_src
    assert '_ensure_domain_workers' in main_src
    assert 'refresh_open_account_pages' in browser_src
    assert 'QQ88_SYNC_BARRIER' in browser_src
    assert '_wait_qq88_sync_barrier' in browser_src
    assert 'click_skew' in browser_src
    assert 'ACCOUNT_LIMIT' in main_src and 'KHÔNG khóa account' in main_src
    assert 'source_kind TEXT NOT NULL' in durable_src
    # v4.7.7: giới hạn riêng e39, cửa sổ phạt 429, chỉ số chờ, kênh V79 Tri Ân
    assert '"e39code.com": (get_int_env("E39_REQUESTS_PER_MINUTE"' in config_src
    assert 'RATE_LIMIT_DOMAIN_PENALTY_SECONDS' in config_src
    assert 'def penalize' in main_src and '_submit_wait_metrics' in main_src
    assert '-1002022766330' in config_src
    assert 'sync_expected INTEGER NOT NULL' in durable_src
    # PATCH_MARKER_2026-12-14-telethon-dc-diag-metric
    logger_src = (ROOT / 'logger_setup.py').read_text(encoding='utf-8')
    baseline_src = (ROOT / 'baseline_report.py').read_text(encoding='utf-8')
    for src in (main_src, logger_src, baseline_src):
        assert 'PATCH_MARKER_2026-12-14-telethon-dc-diag-metric' in src
    assert 'register_telethon_diag_client' in logger_src
    assert 'TelethonConnectionDiagFilter' in logger_src
    assert '_log_submit_metric' in main_src
    assert 'if raw.get("latency_ms"):' not in main_src
    # PATCH_MARKER_2026-12-15-telegram-updates-p0
    tg_src = (ROOT / 'tg_ingest.py').read_text(encoding='utf-8')
    for src in (main_src, tg_src, config_src):
        assert 'PATCH_MARKER_2026-12-15-telegram-updates-p0' in src
    assert 'catch_up=bool(getattr(Config, "TELEGRAM_CATCH_UP", True))' in main_src
    assert main_src.index('await setup_telegram_handler()') < main_src.index('logger.warning("🔥 client.start()...")')
    assert main_src.count('GetStateRequest') == 1  # RxAge clock offset only
    assert 'max_hot_channels' in tg_src and 'channel_diff_limit' in tg_src
    assert 'session.process_entities(result)' not in tg_src
    # PATCH_MARKER_2026-12-15-telegram-push-p0
    push_src = (ROOT / 'push_notifications.py').read_text(encoding='utf-8')
    for src in (main_src, config_src, push_src):
        assert 'PATCH_MARKER_2026-12-15-telegram-push-p0' in src
    assert 'PushDeviceRegistrar' in main_src and 'UpdateServiceNotification' in main_src
    assert 'TELEGRAM_PUSH_TOKEN_TYPE' in config_src
    assert 'validate_push_token' in push_src and 'classify_push_payload' in push_src
    # PATCH_MARKER_2026-12-15-message-flow-p0
    qm_src = (ROOT / 'queue_manager.py').read_text(encoding='utf-8')
    for src in (main_src, tg_src, config_src, qm_src):
        assert 'PATCH_MARKER_2026-12-15-message-flow-p0' in src
    assert 'receiver_ref.mark_fast_handled' not in main_src
    assert 'max_batch=128' in main_src
    # PATCH_MARKER_2026-12-15-spoiler-latency-p0
    latency_src = (ROOT / 'spoiler_latency.py').read_text(encoding='utf-8')
    assert 'PATCH_MARKER_2026-12-15-spoiler-latency-p0' in latency_src
    assert 'SpoilerLatencyTracker' in main_src and '_spoiler_latency.record' in main_src
    # PATCH_MARKER_2026-12-15-channel-recovery-p0
    recovery_src = (ROOT / 'channel_recovery.py').read_text(encoding='utf-8')
    assert 'PATCH_MARKER_2026-12-15-channel-recovery-p0' in recovery_src
    assert 'DeferredChannelRecovery' in main_src and '_channel_recovery.defer' in main_src
    assert 'Config.CHANNEL_CONFIG.pop(dead_cid, None)' in main_src and 'dead_cfg' in main_src
    # PATCH_MARKER_2026-12-15-rx-age-diag-p0
    rx_src = (ROOT / 'rx_diagnostics.py').read_text(encoding='utf-8')
    assert 'PATCH_MARKER_2026-12-15-rx-age-diag-p0' in rx_src
    assert 'RxAgeTracker' in main_src and '_rx_age_tracker.observe' in main_src
    # PATCH_MARKER_2026-12-15-hot12-exact
    config_src = (ROOT / 'config.py').read_text(encoding='utf-8')
    assert 'PATCH_MARKER_2026-12-15-hot12-exact' in config_src
    assert 'HOT_CHANNEL_IDS' in config_src and 'hot_chats_provider' in main_src
    # PATCH_MARKER_2026-12-15-console-diag-visibility
    assert 'PATCH_MARKER_2026-12-15-console-diag-visibility' in logger_src
    for signal in ('[HOT]', '[RxAge]', '[RxAgeChannel]', '[Rx-Stat]', '[PushP0]', '[TelegramP0]', '[SpoilerLatency]', '✅ BOT READY', 'workers started'):
        assert signal in logger_src, f'console diagnostic signal missing: {signal}'
    # PATCH_MARKER_2026-12-15-url-auto-learn
    url_src = (ROOT / 'url_fallback.py').read_text(encoding='utf-8')
    direct_src = (ROOT / 'browser_direct_api.py').read_text(encoding='utf-8')
    hybrid_src = (ROOT / 'hybrid_token_harvester.py').read_text(encoding='utf-8')
    for src in (config_src, url_src, main_src, browser_src, direct_src, hybrid_src, logger_src):
        assert 'PATCH_MARKER_2026-12-15-url-auto-learn' in src
    assert '_learn_auto_urls_from_message' in main_src
    assert 'goto_candidate_urls' in browser_src and 'goto_candidate_urls' in direct_src
    assert 'site_active_urls.json' in config_src and 'site_active_urls.json' in url_src
    assert '[URL-AUTO' in logger_src
    # PATCH_MARKER_2026-12-15-url-auto-learn-v2
    assert 'PATCH_MARKER_2026-12-15-url-auto-learn-v2' in url_src
    assert 'landed_url' in url_src and 'validated-redirect' in url_src
    # PATCH_MARKER_2026-12-15-cskh-tail9
    cskh_src = (ROOT / 'cskh_code_parser.py').read_text(encoding='utf-8')
    for src in (cskh_src, config_src, main_src):
        assert 'PATCH_MARKER_2026-12-15-cskh-tail9' in src
    assert config_src.count('"cskh_tail9": True') == 3
    for chat_id in ('9189498294', '8702768946', '8757206865'):
        assert chat_id in config_src
    assert 'extract_cskh_tail9_codes' in cskh_src

    with tempfile.TemporaryDirectory() as td:
        db_path = str(Path(td) / 'inbox.db')
        from durable_inbox import DurableInbox
        inbox = DurableInbox(db_path)
        try:
            [row_id] = inbox.enqueue_many([
                (1, 1, datetime.now(timezone.utc), False, 'x', False, 'hash-v43')
            ])
            row = inbox.claim(row_id)
            assert row
            ids = inbox.create_work_items(row_id, [{
                'code': 'ABC123',
                'domain': 'tangquaqq88.com',
                'target_url': 'https://tangquaqq88.com',
                'source_kind': 'spoiler',
            }], row.get('claim_token'))
            assert ids and ids[0]
            item = inbox.due_work_items()[0]
            assert item['source_kind'] == 'spoiler'
            assert int(item['fanout']) == 0
            assert int(item['sync_expected']) == 1
        finally:
            inbox.close()

    # Existing archive lacks optional slider module; manual verification remains.
    with tempfile.TemporaryDirectory() as td:
        inbox = DurableInbox(str(Path(td) / 'archive.db'))
        try:
            [row_id] = inbox.enqueue_many([(1, 1, datetime.now(timezone.utc), False, 'x', False, 'archive-test')])
            row = inbox.claim(row_id)
            ids = inbox.create_work_items(row_id, [{'code': 'TEST01', 'domain': 'example.test', 'target_url': 'https://example.test'}], row.get('claim_token'))
            assert ids
            inbox.initialize_poll_checkpoint(1, 1)
            report = inbox.archive_live_only()
            assert report['archived_messages'] == 1 and report['archived_items'] == 1
            assert inbox.get(row_id)['status'] == 'ignored'
            assert inbox.pending_ids() == [] and inbox.due_work_items() == []
            assert inbox.load_poll_checkpoints() == {}
            assert inbox.archive_live_only()['archived_messages'] == 0
        finally:
            inbox.close()

    ok = compileall.compile_dir(str(ROOT), rx=_COMPILE_EXCLUDE_RE, quiet=1)
    assert ok, 'compileall failed'
    print('SELF_CHECK_OK: v4.7.7 runtime files + inbox archive + rate-limit/metrics + diag-dc-metric-2026-12-14 + telegram-updates-p0-2026-12-15 + telegram-push-p0-2026-12-15 + message-flow-p0-2026-12-15 + spoiler-latency-p0-2026-12-15 + rx-age-diag-p0-2026-12-15 + hot12-exact-2026-12-15 + console-diag-visibility-2026-12-15 + url-auto-learn-2026-12-15 + cskh-tail9-2026-12-15 + syntax verified')


if __name__ == '__main__':
    main()
