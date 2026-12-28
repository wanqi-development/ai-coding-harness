-- KEYS[4] is a single current projection. XADD and projection updates share the
-- append script, so readers can never observe a cursor ahead of its contents.
local snapshot = KEYS[4]
local frame = cjson.decode(ARGV[2])
local count = tonumber(redis.call('HGET', snapshot, 'count') or '0')
if redis.call('HGET', snapshot, 'valid') == '0' then
    redis.call('HSET', snapshot, 'complete', '0')
end
redis.call('HSET', snapshot, 'valid', '0')
if redis.call('HEXISTS', snapshot, 'complete') == 0 then
    redis.call('HSET', snapshot, 'complete', seq == 1 and '1' or '0')
end
local kind = frame.type
if kind == 'stream_reset' then redis.call('HSET', snapshot, 'complete', '0') end
-- Keep plan_changed and memory_changed in order. A single slot would lose
-- other resource IDs and could overwrite the initial plan record link.
local slot = nil
if kind == 'usage' or kind == 'todos' or kind == 'tool' or
   kind == 'plan' or kind == 'review' or kind == 'changes' then
    slot = 'latest:' .. kind
end
local index = slot and redis.call('HGET', snapshot, slot) or false
local merged = false
if count > 0 and (kind == 'progress_text' or kind == 'reasoning' or kind == 'run') then
    local raw = redis.call('HGET', snapshot, 'event:' .. count)
    local previous = raw and cjson.decode(raw) or nil
    local same = previous and previous.type == kind
    if same and kind == 'run' then
        local left, right = previous.run, frame.run
        same = left and right and left.phase == 'delta' and right.phase == 'delta'
            and left.node_kind == 'model'
            and left.run_id == right.run_id and left.node_kind == right.node_kind
            and left.root_run_id == right.root_run_id and left.parent_run_id == right.parent_run_id
            and left.agent == right.agent and left.name == right.name
            and (left.data or {}).part == (right.data or {}).part
        if same then left.content = (left.content or '') .. (right.content or '') end
    elseif same then
        same = previous.run_id == frame.run_id and previous.agent == frame.agent
            and previous.parent_run_id == frame.parent_run_id
        if same then previous.content = (previous.content or '') .. (frame.content or '') end
    end
    if same and string.len(cjson.encode(previous)) <= 8192 then
        redis.call('HSET', snapshot, 'event:' .. count, cjson.encode(previous))
        merged = true
    end
end
if not merged then
    if index then
        redis.call('HSET', snapshot, 'event:' .. index, ARGV[2])
    else
        count = count + 1
        redis.call('HSET', snapshot, 'event:' .. count, ARGV[2], 'count', count)
        if slot then redis.call('HSET', snapshot, slot, count) end
    end
end
redis.call('HSET', snapshot, 'last_seq', seq, 'valid', '1')
redis.call('EXPIRE', snapshot, ARGV[3])
