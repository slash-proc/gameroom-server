"""Use forwarding information only from configured proxy peers."""
import ipaddress


class ClientAddress:
    def __init__(self, networks):
        self.trusted = tuple(ipaddress.ip_network(value.strip()) for value in networks.split(",") if value.strip())

    def __call__(self, request):
        peer = request.remote
        if not self.trusted or not peer:
            return peer
        try:
            address = ipaddress.ip_address(peer)
            for hop in reversed(request.headers.get("X-Forwarded-For", "").split(",")):
                if not any(address in network for network in self.trusted):
                    break
                address = ipaddress.ip_address(hop.strip())
        except ValueError:
            return peer
        return str(address)
