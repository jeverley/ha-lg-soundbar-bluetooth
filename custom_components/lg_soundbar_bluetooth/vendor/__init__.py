"""A copy of lg-soundbar-bluetooth, for a test build only.

It is the library's feature/speaker-mute branch (muting speakers one by
one, offered as the LG app offers its speaker by speaker sound check), so
the speaker test can be tried on a real soundbar before it is released.
Released builds use the library from PyPI instead.

One change from that branch, for the test only: the muted speakers
(0d/44 with no payload) are asked for at start-up whenever the speaker
mute is offered, not only with the speaker mute flag, to see whether a
soundbar without the flag answers.
"""
