"""An isolated owner/password room for generated media checks."""
from tests.presenter_fixture import local_device
from server.viewers import ViewerAccess

PASSWORD = "generated-test-stream-password"


async def create_room(server, origin, password=PASSWORD):
    credentials = local_device(server.hub, origin)
    device = server.hub.devices[credentials["device_id"]]
    device["origin"] = origin
    await server.hub.viewer_password(device, password)
    room = server.hub.new_room(device)
    return room, credentials


async def unlock(page, password=PASSWORD):
    await page.locator('#stream-password').fill(password)
    await page.locator('#unlock-stream').click()
    await page.locator('#watch-layout').wait_for(state='visible')
    await page.locator('#viewer-name').fill('Test viewer')


def discord_invite(room, name="Discord viewer"):
    return ViewerAccess.discord_invite(room, {"name": name, "guild_id": "10", "user_id": "20"})
