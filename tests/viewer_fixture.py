"""An isolated owner/password room for generated media checks."""
import secrets
from server.control import digest
from server.viewers import ViewerAccess

PASSWORD = "generated-test-stream-password"


async def create_room(server, origin, password=PASSWORD):
    device_id, token = secrets.token_hex(16), secrets.token_urlsafe(32)
    device = {"id": device_id, "name": "Test relay", "origin": origin, "token_hash": digest(token)}
    server.hub.devices[device_id] = device
    await server.hub.viewer_password(device, password)
    room = server.hub.new_room(device)
    return room, token


async def unlock(page, password=PASSWORD):
    await page.locator('#stream-password').fill(password)
    await page.locator('#unlock-stream').click()
    await page.locator('#watch-layout').wait_for(state='visible')
    await page.locator('#viewer-name').fill('Test viewer')


def discord_invite(room, name="Discord viewer"):
    return ViewerAccess.discord_invite(room, {"name": name, "guild_id": "10", "user_id": "20"})
