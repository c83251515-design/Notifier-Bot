-- PSX notifier. Run the lines the bot's /setup gives you; the same lines work on every account.
local CFG = {
    BEAT_SECONDS = 20,
    SCAN_SECONDS = 3,
    MERCHANT_WORD = "merchant",  -- looked for in the game's system chat messages
    MERCHANT_COOLDOWN = 60,
}

local env = getgenv and getgenv() or _G
local hooks, user_id = env.PSX_WEBHOOKS, env.PSX_DISCORD_ID
local send_request = request or http_request or (syn and syn.request) or (http and http.request)
for _, kind in ipairs({ "huges", "merchant", "alerts", "status" }) do
    local link = type(hooks) == "table" and hooks[kind]
    if type(link) ~= "string" or not string.match(link, "^https://[%w%.]*discord%.com/api/webhooks/%d+/[%w_%-]+$") then
        warn("[PSX notify] PSX_WEBHOOKS." .. kind .. " is missing; run /setup again")
        return
    end
end
if not send_request then warn("[PSX notify] executor has no request function") return end
local url = hooks.status

if env.psx_notify_stop then env.psx_notify_stop() end
local alive, connections = true, {}
env.psx_notify_stop = function()
    alive = false
    for _, connection in ipairs(connections) do connection:Disconnect() end
end

local HttpService = game:GetService("HttpService")
local GuiService = game:GetService("GuiService")
if not game:IsLoaded() then game.Loaded:Wait() end
local Player = game:GetService("Players").LocalPlayer
local library = require(game:GetService("ReplicatedStorage"):WaitForChild("Framework"):WaitForChild("Library"))

-- returns the response, or nil and the HTTP status when there was one
local function call(method, target, body)
    for _ = 1, 3 do
        local ok, response = pcall(send_request, { Url = target, Method = method,
            Headers = { ["Content-Type"] = "application/json" }, Body = HttpService:JSONEncode(body) })
        if not ok or type(response) ~= "table" then
            warn("[PSX notify] request failed: " .. tostring(response))
            return nil
        end
        local code = tonumber(response.StatusCode or response.status_code)
        if code ~= 429 then
            if not code or code >= 300 then
                warn("[PSX notify] Discord answered " .. tostring(code))
                return nil, code
            end
            return response
        end
        local decoded, data = pcall(HttpService.JSONDecode, HttpService, response.Body)
        task.wait(decoded and type(data) == "table" and tonumber(data.retry_after) or 5)
    end
    return nil, 429
end

local watched, pending, last_command, primed = {}, nil, nil, false
local enabled = {} -- filled from the bot's settings embed; a missing entry means on

local function read_settings(response)
    local ok, data = pcall(HttpService.JSONDecode, HttpService, response.Body)
    local embed = ok and type(data) == "table" and type(data.embeds) == "table" and data.embeds[1]
    if not embed or type(embed.description) ~= "string" then primed = true return end
    watched = {}
    for name in string.gmatch(string.match(embed.description, "watch: ([^\n]+)") or "", "[^|]+") do
        table.insert(watched, name)
    end
    local action, id = string.match(embed.description, "cmd: (%a+) (%d+)")
    -- a command already there when the script started is old, so it is not run again
    if id and id ~= last_command then
        if primed then pending = action end
        last_command = id
    end
    primed = true
    for name, state in string.gmatch(embed.description, "(%a+): (%a+)") do
        enabled[name] = state == "on"
    end
end

-- channel: which webhook; image: optional thumbnail link
local function notify(channel, title, text, color, ping, feature, image)
    if feature and enabled[feature] == false then return end
    local mention = ping and (enabled.ping ~= false or (feature == "huge" and enabled.hugeping == true)) and type(user_id) == "string" and string.match(user_id, "^%d+$") ~= nil
    local footer = Player.Name
    if channel == "merchant" then footer = footer .. " | " .. tostring(game.JobId) end
    return call("POST", hooks[channel], {
        content = mention and ("<@" .. user_id .. ">") or "",
        allowed_mentions = { parse = {}, users = mention and { user_id } or nil },
        embeds = { { title = title, description = text, color = color,
            thumbnail = image and { url = image } or nil,
            footer = { text = footer }, timestamp = DateTime.now():ToIsoDate() } },
    })
end

local function commas(number)
    local text = string.format("%.0f", number)
    local count
    repeat text, count = string.gsub(text, "^(%d+)(%d%d%d)", "%1,%2") until count == 0
    return text
end

local function hatch_state()
    local hook = env.psx_hook
    if not (hook and hook.stats and type(hook.stats.hatches) == "number") then return nil end
    local ok, egg = pcall(function() return hook.hatch_api.get().egg end)
    local running_ok, running = pcall(function() return hook.hatch_running() end)
    return hook.stats.hatches, ok and egg or nil, running_ok and running == true
end

local function get_save()
    local ok, save = pcall(function() return library.Save.Get() end)
    if ok and type(save) == "table" and type(save.Pets) == "table" then return save end
end

local function huge_name(pet)
    local info = library.Directory.Pets[tostring(pet.id)]
    if not (info and info.huge) then return nil end
    local variant = pet.dm and "Dark Matter " or pet.r and "Rainbow " or pet.g and "Golden " or ""
    return variant .. tostring(info.name or pet.id), info
end

local function pet_label(pet, info)
    local variant = pet.dm and "Dark Matter " or pet.r and "Rainbow " or pet.g and "Golden " or ""
    return variant .. tostring(info.name or pet.id)
end

-- The directory's image field name is not known, so take any asset id, preferring "thumb" keys.
local function icon_url(info, golden)
    local best, best_score
    for key, value in pairs(info) do
        local asset = type(value) == "string" and string.match(value, "^rbxassetid://(%d+)$")
        if asset then
            local name = string.lower(tostring(key))
            local score = (string.find(name, "thumb", 1, true) and 2 or 0)
                + ((string.find(name, "gold", 1, true) ~= nil) == (golden == true) and 1 or 0)
            if not best_score or score > best_score then best, best_score = asset, score end
        end
    end
    if not best then
        warn("[PSX notify] no image id found for this pet")
        return nil
    end
    local ok, result = pcall(function()
        local body = game:HttpGet("https://thumbnails.roblox.com/v1/assets?assetIds=" .. best
            .. "&size=420x420&format=Png")
        return HttpService:JSONDecode(body).data[1].imageUrl
    end)
    if ok and type(result) == "string" and result ~= "" then return result end
    warn("[PSX notify] could not load the pet image")
end

local save = get_save()
while alive and not save do task.wait(1) save = get_save() end
if not alive then return end

local known = {} -- pet uid -> true; what is owned at start is never announced
for _, pet in pairs(save.Pets) do
    if pet.uid then known[pet.uid] = true end
end

local started, was_full = os.clock(), false
-- currency keys in the save are spaced ("Tech Coins"); single words are listed here
local SINGLE_WORD = { Diamonds = true, Gems = true, Coins = true, Stars = true, Popsicles = true, RAP = true }
local function is_currency(key)
    return SINGLE_WORD[key] == true or string.find(key, " ", 1, true) ~= nil
end

local function status_text()
    local lines = { string.format("🟢 Online as %s | %d min | updated <t:%d:R>",
        Player.Name, math.floor((os.clock() - started) / 60), os.time()) }
    -- lets the bot watch this game for updates
    if tonumber(game.GameId) then table.insert(lines, string.format("Game: %.0f", game.GameId)) end
    local current = get_save()
    if current then
        local count, huges = 0, {}
        for _, pet in pairs(current.Pets) do
            count = count + 1
            local name = huge_name(pet)
            if name then huges[name] = (huges[name] or 0) + 1 end
        end
        table.insert(lines, "Pets: " .. commas(count))
        if type(current.MaxSlots) == "number" then table.insert(lines, "Slots: " .. commas(current.MaxSlots)) end
        -- only known when the hatch script publishes its counter
        local hatch = env.psx_hook
        if hatch and hatch.stats and type(hatch.stats.hatches) == "number" then
            table.insert(lines, "Hatched: " .. commas(hatch.stats.hatches))
        end
        local keys = {}
        for key, value in pairs(current) do
            if type(key) == "string" and type(value) == "number" and value > 0 and value < math.huge and is_currency(key) then
                table.insert(keys, key)
            end
        end
        table.sort(keys)
        local _, egg, running = hatch_state()
        local info = running and egg and library.Directory.Eggs and library.Directory.Eggs[egg]
        if info and type(info.cost) == "number" and info.cost > 0 and type(current[info.currency]) == "number" then
            table.insert(lines, "Egg left: " .. commas(math.floor(current[info.currency] / info.cost)))
        end
        for _, key in ipairs(keys) do table.insert(lines, key .. ": " .. commas(current[key])) end
        for name, amount in pairs(huges) do table.insert(lines, name .. ": " .. amount) end
    end
    local length, kept = 0, {}
    for _, line in ipairs(lines) do
        length = length + #line + 1
        if length > 1900 then break end
        table.insert(kept, line)
    end
    return table.concat(kept, "\n")
end

-- eggs since the last huge, kept on disk so it survives rejoins
local luck_file = "psx_luck_" .. Player.Name .. ".txt"
local since, counted_from_huge, last_count = 0, false, nil
if readfile and isfile and isfile(luck_file) then
    local saved, flag = string.match(readfile(luck_file), "^(%d+) (%d)$")
    since, counted_from_huge = tonumber(saved) or 0, flag == "1"
end
local function count_eggs()
    local hatches = hatch_state()
    if not hatches then return end
    if last_count then since = since + (hatches >= last_count and hatches - last_count or hatches) end
    last_count = hatches
    if writefile then writefile(luck_file, since .. " " .. (counted_from_huge and 1 or 0)) end
end
count_eggs()

local function huge_details(label)
    local hatches, egg = hatch_state()
    if not hatches then return label end
    count_eggs()
    local text = label .. "\nEgg: " .. tostring(egg or "unknown") .. "\n"
        .. (counted_from_huge and "Eggs since last huge: " or "Eggs since tracking started: ") .. commas(since)
    since, counted_from_huge = 0, true
    if writefile then writefile(luck_file, "0 1") end
    return text
end

-- the status message id is kept on disk, so a rejoin or re-run edits the same message
local ID_FILE = "psx_notify_" .. Player.Name .. ".txt"
local hook_id = string.match(url, "/webhooks/(%d+)/")
local message_id
if isfile and readfile then
    local ok, text = pcall(function() return isfile(ID_FILE) and readfile(ID_FILE) end)
    if ok and type(text) == "string" then
        local saved_hook, saved_message = string.match(text, "^(%d+):(%d+)$")
        if saved_hook == hook_id then message_id = saved_message end
    end
end

local function beat()
    if not message_id then
        local response = call("POST", url .. "?wait=true", { content = status_text() })
        if not response then return end
        local ok, data = pcall(HttpService.JSONDecode, HttpService, response.Body)
        if not (ok and type(data) == "table" and data.id) then return end
        message_id = data.id
        if writefile then pcall(writefile, ID_FILE, hook_id .. ":" .. message_id) end
    end
    -- the bot counts edits, so a new message is edited at once
    local response, code = call("PATCH", url .. "/messages/" .. message_id, { content = status_text() })
    -- only a deleted message is replaced; a network error keeps the id for the next beat
    if not response and code == 404 then message_id = nil end
    if response then read_settings(response) end
end

-- one beat up front, so saved settings apply before the first alert
local first_ok, first_err = pcall(beat)
if not first_ok then warn("[PSX notify] heartbeat: " .. tostring(first_err)) end

task.spawn(function()
    while alive do
        task.wait(CFG.BEAT_SECONDS)
        local ok, err = pcall(beat)
        if not ok then warn("[PSX notify] heartbeat: " .. tostring(err)) end
    end
end)

task.spawn(function()
    while alive do
        local current = get_save()
        if current then
            local count = 0
            for _, pet in pairs(current.Pets) do
                count = count + 1
                if pet.uid and not known[pet.uid] then
                    known[pet.uid] = true
                    local name, info = huge_name(pet)
                    if name and enabled.huge ~= false then
                        notify("huges", "🎉 New huge pet", huge_details(name), 0xFF286E, true, "huge", icon_url(info, pet.g))
                    end
                    local found = library.Directory.Pets[tostring(pet.id)]
                    if not name and found and found.name then
                        for _, wanted in ipairs(watched) do
                            if string.find(string.lower(tostring(found.name)), wanted, 1, true) then
                                notify("huges", "⭐ Watched pet", pet_label(pet, found), 0xFFD23F, true, nil, icon_url(found, pet.g))
                                break
                            end
                        end
                    end
                end
            end
            local full = type(current.MaxSlots) == "number" and count >= current.MaxSlots
            if full and not was_full then
                notify("alerts", "📦 Inventory full", count .. "/" .. current.MaxSlots, 0xE0A020, true, "inventory")
            end
            was_full = full
        end
        task.wait(CFG.SCAN_SECONDS)
    end
end)

local TeleportService = game:GetService("TeleportService")
local LOADER = "https://raw.githubusercontent.com/c83251515-design/Notifier-Bot/refs/heads/main/notifier.lua"

-- runs the tracker again after a teleport, when the executor supports it
local queue = queue_on_teleport or queueonteleport or (syn and syn.queue_on_teleport)
if queue and not env.psx_queued then
    env.psx_queued = true
    local lines = { "repeat task.wait() until game:IsLoaded()", "getgenv().PSX_WEBHOOKS = {" }
    for kind, link in pairs(hooks) do table.insert(lines, string.format("%s = %q,", kind, link)) end
    table.insert(lines, "}")
    table.insert(lines, string.format("getgenv().PSX_DISCORD_ID = %q", tostring(user_id)))
    table.insert(lines, string.format("loadstring(game:HttpGet(%q))()", LOADER))
    pcall(queue, table.concat(lines, "\n"))
end

local function rejoin_game()
    for attempt = 1, 3 do
        local ok, err = pcall(function() TeleportService:Teleport(game.PlaceId, Player) end)
        if not ok then warn("[PSX notify] rejoin failed: " .. tostring(err)) end
        task.wait(30 * attempt)
    end
end

local function best_pets()
    local current = get_save()
    if not current then return "Save not available." end
    local groups, list = {}, {}
    for _, pet in pairs(current.Pets) do
        local info = library.Directory.Pets[tostring(pet.id)]
        if info then
            local label = pet_label(pet, info)
            local group = groups[label]
            if not group then
                group = { label = label, count = 0,
                    rank = (info.huge and 10 or 0) + (pet.dm and 3 or pet.r and 2 or pet.g and 1 or 0) }
                groups[label] = group
                table.insert(list, group)
            end
            group.count = group.count + 1
        end
    end
    table.sort(list, function(a, b)
        if a.rank ~= b.rank then return a.rank > b.rank end
        return a.label < b.label
    end)
    local lines = {}
    for i = 1, math.min(#list, 30) do table.insert(lines, list[i].label .. " x" .. list[i].count) end
    return table.concat(lines, "\n")
end

local function run_command(action)
    if action == "inventory" then
        notify("huges", "🎒 Best pets", best_pets(), 0x408CFF, false)
    elseif action == "rejoin" then
        notify("alerts", "🔁 Rejoining", "Requested from Discord.", 0x408CFF, false)
        rejoin_game()
    elseif action == "stop" then
        env.psx_notify_stop() -- first, so the kick is not treated as a disconnect
        notify("alerts", "🔴 Disconnected", "Stopped from Discord.", 0xC84141, false)
        Player:Kick("Stopped from Discord")
    end
end

task.spawn(function()
    while alive do
        local action = pending
        pending = nil
        if action then
            local ok, err = pcall(run_command, action)
            if not ok then warn("[PSX notify] command failed: " .. tostring(err)) end
        end
        task.wait(2)
    end
end)

-- the hatch script prints why the server refused a buy
local refusal, refused_at = nil, -1e9
table.insert(connections, game:GetService("LogService").MessageOut:Connect(function(message)
    local reason = string.match(message, "%[PSX turbo%] refused: (.+)") or string.match(message, "%[PSX%] Refused: (.+)")
    if reason then refusal, refused_at = reason, os.clock() end
end))

task.spawn(function()
    local seen, progressed, told, was_running = nil, os.clock(), false, false
    while alive do
        pcall(count_eggs)
        local hatches, _, running = hatch_state()
        if hatches then
            if hatches ~= seen then
                seen, progressed, told = hatches, os.clock(), false
                was_running = was_running or running
            end
            was_running = was_running or running
            local recent = os.clock() - refused_at < 180
            -- stopping by hand leaves no refusal, so it is not reported
            if was_running and not told and os.clock() - progressed > 90 and (running or recent) then
                told = true
                notify("alerts", "🥚 Hatching stopped", recent and refusal or "No reason was given.",
                    0xE0A020, true, "hatch")
            end
        end
        task.wait(10)
    end
end)

table.insert(connections, Player.Idled:Connect(function()
    if enabled.antiafk == false then return end
    local ok, err = pcall(function()
        local VirtualUser = game:GetService("VirtualUser")
        VirtualUser:CaptureController()
        VirtualUser:ClickButton2(Vector2.new())
    end)
    if not ok then warn("[PSX notify] anti-AFK failed: " .. tostring(err)) end
end))

table.insert(connections, GuiService.ErrorMessageChanged:Connect(function()
    local message = GuiService:GetErrorMessage()
    if message == "" then return end
    -- a failed teleport (server hop) shows an error too, but the account is still in the game
    local ok, kind = pcall(function() return GuiService:GetErrorType() end)
    if ok and string.find(tostring(kind), "Teleport", 1, true) then return end
    env.psx_notify_stop()
    notify("alerts", "🔴 Disconnected", message, 0xC84141, true, "disconnect")
    -- rejoining after a login elsewhere would only kick that device
    if enabled.rejoin ~= false and not string.find(string.lower(message), "same account", 1, true) then
        task.wait(10)
        rejoin_game()
    end
end))

-- the game announces the merchant in system chat, wrapped in rich text tags
local next_merchant = {}
local ok, err = pcall(function()
    table.insert(connections, game:GetService("TextChatService").MessageReceived:Connect(function(message)
        if message.TextSource ~= nil then return end -- a player typed it
        local text = string.gsub(message.Text, "<[^<>]*>", "")
        local lower = string.lower(text)
        if not string.find(lower, CFG.MERCHANT_WORD, 1, true) then return end
        local left = string.find(lower, "departed", 1, true) ~= nil
        if os.clock() < (next_merchant[left] or 0) then return end
        next_merchant[left] = os.clock() + CFG.MERCHANT_COOLDOWN
        if not left then notify("merchant", "🛒 Merchant arrived", text, 0x408CFF, true, "merchant") end
    end))
end)
if not ok then warn("[PSX notify] merchant alerts unavailable: " .. tostring(err)) end

notify("alerts", "✅ Tracker connected", Player.Name .. " is being tracked.", 0x2EAA5A, false)
