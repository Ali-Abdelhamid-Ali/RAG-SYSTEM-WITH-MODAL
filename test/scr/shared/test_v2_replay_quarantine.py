"""Exercise the actual atomic Lua reservation on offline Unix-socket Redis."""
import asyncio
import shutil
import subprocess
import time

import pytest

from scr.shared.service_auth import RedisReplayStore, ServiceAuthUnavailable


@pytest.fixture
def replay_redis(tmp_path):
    executable = shutil.which("redis-server")
    if executable is None:
        pytest.skip("offline redis-server binary is unavailable")
    path = tmp_path / "replay.sock"
    process = subprocess.Popen([executable, "--port", "0", "--unixsocket", str(path), "--save", "", "--appendonly", "no"],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(100):
            if path.exists():
                break
            if process.poll() is not None:
                pytest.skip("sandbox refuses local Unix-socket Redis")
            time.sleep(.01)
        if not path.exists():
            pytest.fail("offline Redis did not start")
        yield path
    finally:
        process.terminate()
        process.wait(timeout=5)


@pytest.mark.integration
def test_loss_and_epoch_change_quarantine_before_atomic_nonce_reservation(replay_redis):
    import redis.asyncio as redis
    async def scenario():
        client = redis.Redis(unix_socket_path=str(replay_redis), decode_responses=True)
        store = RedisReplayStore(client, namespace="TEST-replay")
        try:
            with pytest.raises(ServiceAuthUnavailable):
                await store.consume(key="TEST-nonce", ttl_seconds=420)
            marker = await client.get("TEST-replay:epoch")
            epoch, ready = marker.split(":")
            clock = await client.time()
            assert int(ready) >= clock[0] * 1000 + 359_000
            assert await client.get("TEST-replay:TEST-nonce") is None
            # Simulate the quarantine elapsing without sleeping six minutes.
            await client.set("TEST-replay:epoch", epoch + ":0")
            assert await store.consume(key="TEST-nonce", ttl_seconds=420)
            assert not await store.consume(key="TEST-nonce", ttl_seconds=420)
            # Same-boot FLUSH/state loss is detected atomically too.
            await client.flushdb()
            with pytest.raises(ServiceAuthUnavailable):
                await store.consume(key="TEST-nonce", ttl_seconds=420)
            await client.set("TEST-replay:epoch", "different-process-epoch:0")
            with pytest.raises(ServiceAuthUnavailable):
                await store.consume(key="TEST-another-nonce", ttl_seconds=420)
            assert await client.get("TEST-replay:TEST-another-nonce") is None
        finally:
            await store.close()
    asyncio.run(scenario())


def test_quarantine_response_never_becomes_an_accepted_nonce():
    """Wrapper/atomicity regression also runs where listeners are unavailable."""
    class RedisScript:
        def __init__(self):
            self.result = -1
            self.calls = []
        async def eval(self, script, count, epoch, nonce, ttl):
            self.calls.append((script, count, epoch, nonce, ttl))
            return self.result
    async def scenario():
        client = RedisScript()
        store = RedisReplayStore(client, namespace="TEST-offline")
        with pytest.raises(ServiceAuthUnavailable):
            await store.consume(key="TEST-nonce", ttl_seconds=420)
        script, count, epoch, nonce, ttl = client.calls[0]
        assert count == 2 and epoch.endswith(":epoch") and nonce.endswith(":TEST-nonce") and ttl == 420
        assert script.index("redis.call('INFO'") < script.index("redis.call('SET', KEYS[2]")
        assert script.index("if now < tonumber(ready)") < script.index("redis.call('SET', KEYS[2]")
        assert "\r" not in script
        assert "run_id:([^\\r\\n]+)" in script
        assert "421000" in script  # full TTL + skew boundary, >= contract 360s
        client.result = 1
        assert await store.consume(key="TEST-fresh", ttl_seconds=420)
        client.result = 0
        assert not await store.consume(key="TEST-fresh", ttl_seconds=420)
    asyncio.run(scenario())


def test_actual_lua_program_covers_boot_flush_restart_and_atomic_replay_offline(tmp_path):
    executable = shutil.which('lua')
    if executable is None:
        pytest.skip('offline Lua interpreter is unavailable')
    script = tmp_path / 'reservation.lua'
    script.write_text(RedisReplayStore._RESERVE)
    harness = tmp_path / 'verify.lua'
    harness.write_text(r'''
local state = {}
local boot, now, consumed = 'boot-a', 1000000, 0
KEYS, ARGV = {'TEST-epoch', 'TEST-nonce'}, {'420'}
redis = {call = function(command, key, value, option, exp, ttl)
    if command == 'INFO' then return 'run_id:' .. boot .. '\r\n' end
    if command == 'TIME' then return {tostring(math.floor(now / 1000)), tostring((now % 1000) * 1000)} end
    if command == 'GET' then return state[key] end
    if command == 'SET' then
        if option == 'NX' and state[key] then return false end
        if option == 'NX' then assert(exp == 'EX' and ttl == '420'); consumed = consumed + 1 end
        state[key] = value
        return 'OK'
    end
    error('unrecognized Redis command')
end}
local function reserve() return assert(loadfile(arg[1]))() end
assert(reserve() == -1 and consumed == 0)
assert(state['TEST-epoch'] == 'boot-a:1421000')
now = 1420999
assert(reserve() == -1 and consumed == 0)
now = 1421000
assert(reserve() == 1 and consumed == 1)
assert(reserve() == 0 and consumed == 1)
state = {} -- same-boot FLUSH
assert(reserve() == -1 and consumed == 1)
now = now + 421000
assert(reserve() == 1 and consumed == 2)
boot = 'boot-b' -- AOF/snapshot restore into a new server
KEYS[2] = 'TEST-next-nonce'
assert(reserve() == -1 and consumed == 2)
assert(state['TEST-next-nonce'] == nil)
''')
    result = subprocess.run([executable, str(harness), str(script)], capture_output=True, text=True, timeout=5)
    assert result.returncode == 0, result.stderr
