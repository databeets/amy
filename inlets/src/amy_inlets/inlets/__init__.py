"""Built-in signal inlets for amy-inlets."""

from amy_inlets.inlets.amy_channel import AmyChannelInlet
from amy_inlets.inlets.calendar_inlet import CalendarInlet
from amy_inlets.inlets.email_inlet import EmailInlet
from amy_inlets.inlets.github import GitHubInlet
from amy_inlets.inlets.scheduler import SchedulerInlet
from amy_inlets.inlets.slack import SlackInlet, handle_socket_event

__all__ = [
    "AmyChannelInlet",
    "CalendarInlet",
    "EmailInlet",
    "GitHubInlet",
    "SchedulerInlet",
    "SlackInlet",
    "handle_socket_event",
]
