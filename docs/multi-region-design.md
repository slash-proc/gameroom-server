# Deferred design: regional origins and viewer edges

Status: planning only, 2026-12-05. Production work currently targets **one
region and one server process**. This document records the proposed expansion;
node registration, shared identities, peer subscriptions, and regional viewing
links do not exist in the current implementation.

## Constraints

- Each native relay uploads to **one chosen Gameroom server at a time**.
- Keep one Discord application and one interactions endpoint. Adding a region
  must not require another bot or separate Discord account linking.
- Viewers can receive the stream from a nearby regional server. Servers forward
  compressed media without decoding or transcoding it.
- Preserve the native client, Sunshine pairing, WSS transport, shared WASM
  processing, browser player, and read-only viewer permissions.

## Proposed shape

An **origin** receives a stream from its native relay. An **edge** subscribes to
that origin and serves its own viewers. These are roles per stream: the same
server can originate one stream and receive another.

```text
                           CONTROL

Discord application
        |
        | signed HTTPS interaction
        v
Bot + coordinator (inside one existing Gameroom server initially)
        |
        +---- authenticated control ---- EU node ---- relay control WSS
        |
        +---- authenticated control ---- US node ---- relay control WSS

                            MEDIA

Sunshine -> native relay -> EU origin ---- WSS ----> EU viewers
                                 |
                                 | one authenticated peer WSS feed
                                 v
                              US edge ---- WSS ----> US viewers
```

The relay chooses EU in this example. Choosing US reverses the media path;
the bot and coordinator need not move. The coordinator is a logical role that
can initially live in either existing server, without a separate service.

## Identity, presence, and stream location

Use one logical Gameroom installation with a shared identity authority. The
client keeps its device identity and offers a region selector. The selected
node validates that identity with the coordinator and reports its presence.
Sunshine pairing remains on the source machine and is unaffected.

The coordinator owns the authoritative device-to-Discord link and directory:

```text
Device Doug: connected to EU, connection generation 7
Stream abc123: owner Doug, origin EU, generation 7, live
```

`/stream` resolves the caller's device, looks up its connected node, and routes
the command there. That node sends the normal capture command to the native
relay. The current embedded bot's control-service interface is a useful routing
boundary, but today's implementation calls only its local ControlHub.

Avoid independent regional JSON databases for the same logical identities.
Copying databases would not coordinate ownership changes, online presence,
stream starts, or revocation. A small authoritative store and authenticated
node API are sufficient for an initial two-region system.

## Viewer join and peer feed

1. The shared link identifies the logical stream, for example
   `https://watch.example.com/r/abc123#token=...`, independently of its origin.
2. The viewer authorizes with its viewing secret and chooses a viewing region.
   An explicit EU/US selector is sufficient initially; automatic latency-based
   selection can come later. Carry the fragment secret in the client rather
   than moving it into redirect query strings or access logs.
3. If the chosen node is not the origin, it resolves the stream's current
   origin and opens an authenticated peer WSS subscription directly to it.
4. The origin supplies the source description and existing GSW1 compressed
   video/audio records. The edge starts playback at a valid keyframe and
   performs normal local fanout.
5. Additional viewers at the edge share that one subscription. After the last
   viewer leaves, a short idle grace period can keep it warm before closing it.

At a target 60 Mbps video bitrate, three US viewers use approximately one
60 Mbps cross-region feed and 180 Mbps US video egress, plus audio and protocol
overhead. The source machine still uploads one stream. Each room still has one
codec and quality profile for all viewers; regional forwarding adds no adaptive
bitrate or codec conversion.

## Design traps to resolve before implementation

- **Two active origins:** region selection needs an ownership generation or
  lease. Reject stale stream publications and commands; close the old upload
  before starting another. Initially require region selection before a stream
  starts. Seamless midstream migration is deferred.
- **Peer loops:** an edge subscribes directly to the directory's origin, never
  to another edge. Deduplicate subscriptions by stream and generation.
- **Slow receivers:** each outgoing viewer/peer needs a bounded independent
  queue. Viewer isolation now exists in the single-region server; apply the
  same approach to future peer feeds. On overflow, disconnect or
  resynchronize from a keyframe; do not retain unlimited stale media or drop
  arbitrary interdependent video frames and continue decoding them.
- **Keyframe storms:** coalesce and rate-limit requests from viewers and edges.
  Frequent join requests must not recreate the earlier periodic-IDR artifacts
  or overload the source encoder.
- **Distributed permissions:** trusted node credentials authorize peer feeds;
  read-only viewer secrets must not authorize node/control APIs. Stopping a
  stream or revoking access must close peer feeds and viewers everywhere.
  Bound authorization lifetime when an edge loses coordinator contact rather
  than allowing disconnected edges to serve forever.
- **Coordinator outage:** one bot endpoint and authority are initial control
  availability dependencies. Specify whether established streams keep running
  temporarily and how long leases remain valid; fail closed for new ownership
  or authorization decisions. High availability is a later design, not an
  automatic benefit of adding a second media node.
- **WAN physics:** a pull subscription still carries origin-to-edge traffic
  with cross-ocean delay and bandwidth cost. The expected benefit is a nearby
  home-to-origin upload followed by a datacenter-to-datacenter path, not removal
  of the WAN hop. Measure it before claiming lower end-to-end latency.
- **Recovery and accounting:** reconnect peers against the current generation,
  await a fresh keyframe, and count edge viewers separately from peer sockets.
  Current room state is ephemeral; server restart invalidates its active links.

## Bounded implementation sequence for later

1. Shared device identity and Discord ownership; node registration, presence,
   origin directory, and single-origin enforcement.
2. Demand-driven authenticated peer subscriptions; bounded fanout queues,
   keyframe recovery, stop propagation, and explicit failure behavior.
3. Region-independent links and manual viewing/upload region selection.
   Add automatic selection or migration only if needed afterward.

For today's single-region deployment, retain one replica and the existing
local identity database on a persistent volume. Do not introduce placeholder
federation APIs or a distributed database just for this future design. Preserve
the versioned protocol boundary so this can be added deliberately later.
