# Commsol Path Computation Element Service, PCES (v1)

PCE in the sense of the IETF's Path Computation Element (RFC 4655): a path computed on request
from a database of link metrics. MeshCore routes from the sender, so the route an app is given is
the route its packets take.

A room server hosted by Commsol answers one extra MeshCore binary request: **"what is the best
path from node A to node B?"**, by Commsol's link metric (see the PCES tab, or the README's
link metric notes). An app can use the answer as a contact's route: MeshCore routes from the
sender, so a better path in the app means better delivery.

It is the same machinery apps already use to ask a repeater for its status or neighbours:
companion command `CMD_SEND_BINARY_REQ` (50) out, `PUSH_CODE_BINARY_RESPONSE` (0x8C) back.

## Finding a server

A Commsol room server can mark its adverts (feature 1 field, flag `0x20`):

| feature 1 | meaning |
|---|---|
| `(f & 0xFF00) == 0xC500` | a Commsol room server |
| `f & 0x0002` | it answers PCES requests (this document) |
| `f & 0x0001` | it answers slash commands (`/help`) |

A room without the marker may still answer; one that doesn't simply never replies (MeshCore nodes
ignore request types they don't know), so time out as for any request.

## Before asking

Requests are only answered for clients in the room's access list: **log in to the room first**.
A guest login (blank or room password) is enough. The same rule as `GET_STATUS` on a repeater.

## Request

`CMD_SEND_BINARY_REQ` with the room's public key and this request data:

```
[0xC5][version = 1][op] + op data
```

`0xC5` is the request type. Then:

| op | name | op data |
|---|---|---|
| `0x00` | INFO | none |
| `0x01` | PATH | `[width][lenA][A…][lenB][B…]` |
| `0x02` | LINK | `[lenA][A…][lenB][B…]` |

- A node is given by a **public key prefix of 1 to 8 bytes**. **Length 0 means the station that
  answers** (the room's host).
- `width` (PATH only, 1 to 4) is the number of bytes per hop in the answer: use your mesh's path
  hash size, so the answer is a route as-is.
- The request may be followed by padding (MeshCore encrypts in 16-byte blocks); the format is
  self-delimiting.
- A prefix that matches several measured nodes is answered "ambiguous": send a longer one.

## Response

The `PUSH_CODE_BINARY_RESPONSE` data starts with the 4-byte tag MeshCore puts in front of every
response (match it to your request as usual). After the tag:

```
[version = 1][op][status] + data (only when status is 0)
```

| status | meaning |
|---|---|
| 0 | ok |
| 1 | no path (or, for LINK, the link isn't measured) |
| 2 / 3 | A / B unknown: no measured link involves it |
| 4 / 5 | A / B ambiguous: several measured nodes match the prefix |
| 6 | bad request |
| 7 | rate limited (reserved: today an over-limit request gets no answer at all) |
| 8 | no link data yet |
| 9 | unsupported version or op |

Little-endian throughout. SNR is in dB × 4, signed (int8); `-128` means none.

### PATH (op 1): the answer an app routes with

```
[metric u8][weakest-leg SNR int8 x4][flags u8][count u8][count x width bytes]
```

- **metric**: the path's link metric, 0 to 100, which is its **weakest leg's** (a path is only as
  strong as its weakest link). **weakest-leg SNR**: that leg's average SNR.
- **the hops**: the relays in order from A to B, A and B included when they are relays.
- **flags**: bit 0, the path starts at the answering station; bit 1, it ends there. That station is
  never in the hop list (it relays nothing; it is an end).

The best path is the **widest path** (highest weakest-leg metric), fewest hops among equals, over
all of the service's link data (7 days). Nothing about the legs is sent: an app that wants
detail asks LINK for the legs it cares about.

### LINK (op 2): one link, both directions

```
[A->B metric u8][B->A metric u8][A->B SNR int8 x4][B->A SNR int8 x4][A->B samples u16][B->A samples u16][age min u16]
```

`A->B` is how well B hears A. A direction never measured has metric 255, SNR -128, 0 samples.
`age` is the minutes since the newer of the two was last measured.

### INFO (op 0)

```
[window h u16][links u16][newest measurement age min u16][decode limit int8 x4][SF u8]
```

## Worked example

Best path from repeater `9E02…` to the answering station, 2-byte hops:

```
request data   C5 01 01 02 02 9E 02 00
response       <tag 4 bytes> 01 01 00 50 1D 02 02 9E 02 F7 C3
               version 1, PATH, ok; metric 0x50 = 80; weakest SNR 0x1D = 29 / 4 = +7.25 dB;
               flags 2 (ends at the answering station); 2 hops: 9E02, F7C3
```

To reach the room from `9E02`'s side, a packet goes `9E02 → F7C3 →` the station.

## Using the answer as a route

The answer is the path between the two nodes you named. For your own route to a contact, name your
first-hop repeater as A and the contact's last relay (or the contact itself, if it is a relay) as
B, put your own hops in front, and install it as the contact's out path (`CMD_ADD_UPDATE_CONTACT`).
Show the metric and the weakest-leg SNR before you do. If the route stops working, MeshCore floods
and learns a new one as usual.

## Limits

- Each answer is a transmission: at most 5 requests a minute per client (more get no answer), and
  none while the station can't transmit.
- Commsol must be running; the request is held for at most 60 s.
- Every request is logged on the server (PCES > Log, "Requests").

## Server side

`tools/openhop-room-requests.patch` (openhop_repeater) holds requests of type `0xC5` to hosted room
servers; Commsol's `pces.py` answers them. `pces.request()` / `decode_path()` there are
reference encoders / decoders.
