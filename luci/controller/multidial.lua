-- LuCI controller for the multi-dial dashboard.
-- Embeds the Vite/React SPA inside a LuCI page (so LuCI login gates access =
-- multi-user auth) and proxies the SPA's API calls, same-origin, to the local
-- Python daemon on 127.0.0.1:23334. Lua controllers work on op's LuCI 26.x via
-- luci-compat (verified with luci-app-easytier).
module("luci.controller.multidial", package.seeall)

local DAEMON = "http://127.0.0.1:23334"
-- A safe URL path segment: account names (a-z0-9_), device names (dial0), and
-- userid-ish tokens only. Anything with shell metacharacters is rejected, so
-- validated segments are safe to interpolate into the curl command.
local SEG = "^[%w_%.@%-]+$"

function index()
	-- NOT a leaf: the child API routes must remain reachable (a leaf would
	-- swallow trailing path segments as template args).
	entry({"admin", "services", "multidial"},
		template("multidial/dashboard"), _("多拨管理"), 60)
	-- same-origin API proxy (auth-gated by the LuCI session)
	entry({"admin", "services", "multidial", "status"},  call("api_status")).leaf = true
	entry({"admin", "services", "multidial", "reauth"},  call("api_reauth")).leaf = true
	entry({"admin", "services", "multidial", "reload"},  call("api_reload")).leaf = true
	entry({"admin", "services", "multidial", "power"},   call("api_power")).leaf = true
	entry({"admin", "services", "multidial", "sqm"},     call("api_sqm")).leaf = true
	entry({"admin", "services", "multidial", "log"},     call("api_log")).leaf = true
	entry({"admin", "services", "multidial", "history"}, call("api_history")).leaf = true
	entry({"admin", "services", "multidial", "account"}, call("api_account")).leaf = true
	entry({"admin", "services", "multidial", "dial"},    call("api_dial")).leaf = true
	entry({"admin", "services", "multidial", "traffic"}, call("api_traffic")).leaf = true
	entry({"admin", "services", "multidial", "sticky"},  call("api_sticky")).leaf = true
end

local function http() return require "luci.http" end

local function reqmethod()
	return http().getenv("REQUEST_METHOD") or "GET"
end

-- Raw JSON request body (may contain a password) — read as-is, never parsed
-- into the command line.
local function read_body()
	local h = http()
	local b = h.content and h.content() or nil
	return b or ""
end

local HTTP_STATUS_TEXT = {
	[400] = "Bad Request",
	[404] = "Not Found",
	[405] = "Method Not Allowed",
	[500] = "Internal Server Error",
	[502] = "Bad Gateway",
}

local function json_escape(s)
	return tostring(s)
		:gsub("\\", "\\\\")
		:gsub('"', '\\"')
		:gsub("\n", "\\n")
		:gsub("\r", "\\r")
		:gsub("\t", "\\t")
		:gsub("[%z\1-\31]", function(c) return string.format("\\u%04x", c:byte()) end)
end

local function err_json(msg, status)
	local h = http()
	local code = status or 400
	h.status(code, HTTP_STATUS_TEXT[code] or "Error")
	h.prepare_content("application/json")
	h.write('{"error":"' .. json_escape(msg) .. '"}')
end

-- limit query param, clamped to a sane integer (or "" if absent/invalid).
local function limit_qs()
	local l = tonumber(http().formvalue("limit"))
	if l and l > 0 and l <= 2000 then
		return "?limit=" .. tostring(math.floor(l))
	end
	return ""
end

local _req_seq = 0

-- Forward (method, path[, body[, timeout]]) to the daemon via curl. The body,
-- which may carry a secret, goes through a mode-0600 temp file (--data-binary
-- @file) so it never appears in `ps` and is unreadable by non-root users.
-- `path` is built only from fixed literals + SEG-validated segments + integer
-- limits, so the single-quoted url has no injectable content.
local function valid_seg(s)
	return type(s) == "string" and s ~= "." and s:match(SEG) ~= nil and s:find("..", 1, true) == nil
end

local function proxy(method, path, body, timeout)
	local h = http()
	local nixio = require "nixio"
	local fs = require "nixio.fs"
	local url = DAEMON .. path
	local secs = tonumber(timeout) or 8
	local cmd, tmp
	if body ~= nil and body ~= "" then
		-- unique per pid + second + counter; nixio__check_mode takes decimal-coded
		-- octal (600 -> 0600, NOT 384 — 384 fails digit<=7 validation with argerror).
		_req_seq = _req_seq + 1
		tmp = string.format("/tmp/.multidial_req.%d.%d.%d", nixio.getpid(), os.time(), _req_seq)
		local f = nixio.open(tmp, "w", 600)
		if not f then
			return err_json("failed to buffer request", 500)
		end
		local ok = f:writeall(body)
		f:close()
		if not ok then
			fs.unlink(tmp)
			return err_json("failed to buffer request", 500)
		end
		cmd = string.format(
			"curl -s -m %d -w '\\n__MD_HTTP_CODE__:%%{http_code}' -X %s -H 'Content-Type: application/json' --data-binary @%s '%s'",
			secs, method, tmp, url)
	elseif method ~= "GET" then
		cmd = string.format(
			"curl -s -m %d -w '\\n__MD_HTTP_CODE__:%%{http_code}' -X %s '%s'",
			secs, method, url)
	else
		cmd = string.format(
			"curl -s -m %d -w '\\n__MD_HTTP_CODE__:%%{http_code}' '%s'",
			secs, url)
	end
	local p = io.popen(cmd)
	local raw = p and p:read("*a") or ""
	if p then p:close() end
	if tmp then fs.unlink(tmp) end

	local resp, code_str = raw:match("^(.*)\n__MD_HTTP_CODE__:(%d%d%d)$")
	local code = tonumber(code_str)
	if not code or code == 0 or resp == nil or resp == "" then
		h.status(502, "Bad Gateway")
		h.prepare_content("application/json")
		h.write('{"error":"daemon unreachable","dials":[],"accounts":[],' ..
			'"aggregate":{"total":0,"online":0}}')
		return
	end
	if code ~= 200 then
		h.status(code, HTTP_STATUS_TEXT[code] or "Error")
	end
	h.prepare_content("application/json")
	h.write(resp)
end

function api_status() proxy("GET", "/api/status") end
function api_reauth() proxy("POST", "/api/reauth", nil, 30) end
function api_reload() proxy("POST", "/api/reload", nil, 30) end
function api_power()  proxy("POST", "/api/power", read_body(), 15) end
function api_sqm()    proxy("GET", "/api/sqm") end
function api_log()    proxy("GET", "/api/log" .. limit_qs()) end
function api_history() proxy("GET", "/api/history" .. limit_qs()) end
function api_traffic() proxy("GET", "/api/traffic") end

-- GET /sticky -> settings + pins + health; POST /sticky -> partial update (JSON)
function api_sticky()
	if reqmethod() == "POST" then
		proxy("POST", "/api/sticky", read_body(), 15)
	else
		proxy("GET", "/api/sticky")
	end
end

-- POST /account            -> create/update (name is in the JSON body)
-- DELETE /account/<name>   -> delete
function api_account(name)
	local m = reqmethod()
	if m == "DELETE" then
		if not valid_seg(name) then
			return err_json("invalid account name")
		end
		proxy("DELETE", "/api/account/" .. name, nil, 30)
	else
		proxy("POST", "/api/account", read_body(), 15)
	end
end

-- POST   /dial/<device>/<stop|start|mark|rotate|reauth>
-- DELETE /dial/<device>                                   -> decommission (delete one)
function api_dial(device, action)
	if not valid_seg(device) then
		return err_json("invalid device")
	end
	if reqmethod() == "DELETE" and not action then
		return proxy("DELETE", "/api/dial/" .. device, nil, 30)
	end
	if action ~= "stop" and action ~= "start" and action ~= "mark"
		and action ~= "rotate" and action ~= "reauth" then
		return err_json("invalid action")
	end
	local body = (action == "mark") and read_body() or nil
	local timeout = (action == "reauth" or action == "rotate") and 25 or 15
	proxy("POST", "/api/dial/" .. device .. "/" .. action, body, timeout)
end
