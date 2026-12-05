COMMANDS = [
    {"name": "startstream", "description": "Enroll or start your Gameroom presenter and share a watch link", "type": 1,
     "options": [{"name": "preset", "description": "A preset saved in your Gameroom client", "type": 3, "required": False}]},
    {"name": "stream", "description": "Start your linked Gameroom relay and share a watch link", "type": 1,
     "options": [{"name": "preset", "description": "A preset saved in your Gameroom client", "type": 3, "required": False}]},
    {"name": "linkrelay", "description": "Link your Discord account using a code from Gameroom", "type": 1,
     "options": [{"name": "code", "description": "The one-time code shown in your client", "type": 3, "required": True}]},
    {"name": "stopstream", "description": "Stop your linked Gameroom stream and revoke its watch link", "type": 1},
]
