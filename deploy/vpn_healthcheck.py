#!/usr/bin/env python3
"""Recover the existing Telegram VPN, without restarting the bot or losing updates."""
import json
import logging
import subprocess
import time
from pathlib import Path

log = logging.getLogger('judges-vpn-health')
HEARTBEAT = Path('/opt/judges_bot_v2/.cache/telegram-poll.ok')


def poll_is_fresh(now):
    try:
        return 0 <= now - HEARTBEAT.stat().st_mtime < 65
    except OSError:
        return False


def reachable(run):
    try:
        result = run(['curl', '--silent', '--show-error', '--noproxy', '', '--proxy',
                      'http://10.200.0.2:8888', '--connect-timeout', '9', '--max-time', '12',
                      '--output', '/dev/null', '--write-out', '%{http_code}', 'https://api.telegram.org'],
                     capture_output=True, text=True, timeout=14)
        return result.returncode == 0 and result.stdout.strip() in ('200', '302')
    except (OSError, subprocess.TimeoutExpired):
        return False


def check(state_path, run=subprocess.run, now=None, sleep=time.sleep):
    now_real = now is None
    now = time.time() if now is None else now
    # Respect intentional shutdown of the bot.
    if run(['systemctl', 'is-active', '--quiet', 'judges-bot'], timeout=10).returncode != 0:
        return 'bot_stopped'
    try:
        state = json.loads(state_path.read_text())
    except (FileNotFoundError, ValueError):
        state = {}
    # Idle long polls normally complete every 20 s. A slow DNS probe must
    # never tear down a connection that is already receiving updates.
    healthy = poll_is_fresh(now) or reachable(run)
    if not healthy:
        healthy = poll_is_fresh(time.time() if now_real else now)
    state['failures'] = 0 if healthy else state.get('failures', 0) + 1
    status = 'healthy' if state['failures'] == 0 else 'unreachable'
    if state['failures'] >= 2 and now - state.get('last_recovery', 0) >= 180:
        if run(['systemctl', 'is-active', '--quiet', 'judges-bot'], timeout=10).returncode != 0:
            return 'bot_stopped'
        if poll_is_fresh(time.time() if now_real else now):
            state['failures'] = 0
            save(state_path, state)
            return 'healthy'
        state['last_recovery'] = now
        state['failures'] = 0
        # Persist cooldown before restarting anything, including on exceptions.
        save(state_path, state)
        log.warning('Telegram unreachable twice; recovering VPN (bot stays running)')
        try:
            try:
                run(['systemctl', 'stop', 'tinyproxy-cursorvpn'], check=True, timeout=15)
                run(['systemctl', 'restart', 'cursorvpn'], check=True, timeout=30)
            finally:
                # После таймаута VPN мог уже восстановиться. Поднимать
                # прокси можно только при активном изолированном транспорте.
                if run(['systemctl', 'is-active', '--quiet', 'cursorvpn'], timeout=10).returncode == 0:
                    run(['systemctl', 'start', 'tinyproxy-cursorvpn'], check=True, timeout=90)
                else:
                    log.error('VPN unavailable, proxy must remain stopped')
                    raise RuntimeError('VPN has not recovered')
            # Give it time to listen and finish DNS/TLS rather than report failure.
            status = 'recovery_failed'
            for attempt in range(4):
                if reachable(run):
                    status = 'recovered'
                    break
                if attempt < 3:
                    sleep(1)
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            log.error('VPN recovery failed: %s', type(exc).__name__)
            status = 'recovery_failed'
        log.warning('VPN recovery result: %s', status)
    save(state_path, state)
    return status


def save(path, state):
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(state))
    temporary.chmod(0o600)
    temporary.replace(path)


def exit_code(status):
    log.info('Health: %s', status)
    return 1 if status == 'recovery_failed' else 0


if __name__ == '__main__':
    import fcntl
    logging.basicConfig(level=logging.INFO)
    directory = Path('/var/lib/judges-vpn-health')
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (directory / 'lock').open('w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        raise SystemExit(exit_code(check(directory / 'state.json')))
