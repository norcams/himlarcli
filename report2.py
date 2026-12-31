#!/usr/bin/env python
"""
Reports for the NREC cloud.

The 'project' action reports one project: its metadata, the users that
hold a role in it, and the resources it is running. Without
'--verbose' the resources are reported as counts per region, with it
every zone, volume, image and instance is listed in a table of its
own. '--telemetry' adds the project's aggregated cpu, memory, disk and
network use over a time period, drawn as charts, and can be limited to
some of those. '--quota' adds its quotas and how much of each is in
use; a pdf report always includes them.

The 'list' action reports every project the same way, narrowed by
'--type', and 'user' reports the projects one user is in, saying of
each whether they run it or are merely a member. 'resources' reports
every project as one flat row of figures instead - what it holds and
what that comes to in compute and storage - as a table, as json, or
as csv for a spreadsheet.

The 'enddate' and 'quarantine' actions are the ones the cron jobs in
bin/ are built on. 'enddate' counts the days until a project reaches
its end date, 'quarantine' the days a project has spent in quarantine
since; both either print that count for a script to read, with
'--list', or mail the admin and the contact of each project they pick
out, with a listing of everything the project holds attached.

The 'mail' action is the monthly reminder, one mail per project to the
same two people, carrying the pdf report of the month that has just
ended. It leaves out demo projects, projects that are not enabled, and
projects that neither ran nor held anything at all in the period.
'--project' names the projects to mail instead of every one of them,
which is how the action is tried out without writing to the whole
cloud; a project named that way is mailed even where the monthly run
would have left it out, and the run says so.

Every option that takes more than one value - '--telemetry', '--days'
and '--project' - takes them in the same three forms: as separate
arguments, comma separated, or by repeating the option. '--days' takes
a range of counts as well, written 90-100 or 90..100.

The human readable output is rendered with rich, and lives in the
output functions below rather than in himlarcli, so that the library
stays free of presentation. '--format json' prints the whole report as
a single json object instead, for when the output is consumed by
something other than a terminal. The two notifying actions are the
exception: what they print is read by the scripts that call them, and
is printed plainly and unchanged from report.py.
"""

import csv
import json
import math
import os
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache, partial
from http import HTTPStatus
from io import StringIO
from string import Template

from himlarcli import tests
tests.is_virtual_env()

from gnocchiclient import exceptions as gnocchi_exceptions
from rich import box
from rich.console import Console
from rich.rule import Rule
from rich.table import Table
from rich.text import Text

from himlarcli.cinder import Cinder
from himlarcli.designate import Designate
from himlarcli.glance import Glance
from himlarcli.gnocchi import Gnocchi
from himlarcli.keystone import Keystone
from himlarcli.mail import Mail
from himlarcli.nova import Nova
from himlarcli.parser import Parser
from himlarcli import utils as himutils

parser = Parser()
parser.set_autocomplete(True)
options = parser.parse_args()

kc = Keystone(options.config, debug=options.debug)
kc.set_domain(options.domain)
kc.set_dry_run(options.dry_run)
logger = kc.get_logger()
regions = himutils.get_regions(options, kc)

if not regions:
    himutils.fatal('no regions found with this name!')

# Width used when stdout is not a terminal and COLUMNS is not set.
REDIRECT_WIDTH = 200

# Width of the rule under a project name. Fixed rather than the full
# console width, so that the header stays the same tidy length whether
# the report goes to a wide terminal or to a file.
HEADER_WIDTH = 80

# Keystone role name -> label used in the metadata block. Only roles
# that someone actually holds are reported.
ROLE_LABELS = [('user', 'Users'),
               ('superuser', 'Superusers'),
               ('object', 'Object users')]

# The columns of each resource table, as (key, justification). The keys
# are the ones the collect_* functions below produce.
ZONE_COLUMNS = [('id', 'left'),
                ('name', 'left')]
VOLUME_COLUMNS = [('id', 'left'),
                  ('size', 'right'),
                  ('type', 'left'),
                  ('status', 'left'),
                  ('region', 'left')]
SNAPSHOT_COLUMNS = [('id', 'left'),
                    ('name', 'left'),
                    ('size', 'right'),
                    ('status', 'left'),
                    ('volume', 'left'),
                    ('region', 'left')]
IMAGE_COLUMNS = [('id', 'left'),
                 ('name', 'left'),
                 ('created', 'left'),
                 ('size', 'right'),
                 ('type', 'left'),
                 ('owner', 'left'),
                 ('status', 'left'),
                 ('region', 'left')]
INSTANCE_COLUMNS = [('id', 'left'),
                    ('name', 'left'),
                    ('status', 'left'),
                    ('owner', 'left'),
                    ('ipv4', 'left'),
                    ('ipv6', 'left'),
                    ('region', 'left'),
                    ('flavor', 'left'),
                    ('image', 'left')]

# The quotas the report shows, in the printed order, as
# (api key, label, divisor). The divisor turns the number the api
# reports into the unit the label names: nova counts memory in MiB.
# 'instances', 'cores' and 'ram' come from nova, the rest from cinder.
QUOTA_FIELDS = (('instances', 'Instances', 1),
                ('cores', 'vCPUs', 1),
                ('ram', 'Memory (GiB)', 1024),
                ('gigabytes', 'Storage (GiB)', 1),
                ('gigabytes_mass-storage-ssd', 'SSD storage (GiB)', 1),
                ('volumes', 'Volumes', 1),
                ('snapshots', 'Snapshots', 1))

# The volume type the report counts separately, since it is the one
# NREC charges for separately.
SSD_VOLUME_TYPE = 'mass-storage-ssd'

# The figures the resources action reports for every region, as
# key -> the end of the column name it is written under. The region is
# the start of that name: osl_num_instances, bgo_volume_ssd_gb.
RESOURCE_COLUMNS = (('instances', 'num_instances'),
                    ('volumes', 'num_volumes'),
                    ('snapshots', 'num_snapshots'),
                    ('images', 'num_images'),
                    ('ram_mb', 'instance_ram_mb'),
                    ('disk_gb', 'instance_disk_gb'),
                    ('vcpus', 'instance_vcpus'),
                    ('hdd_gb', 'volume_hdd_gb'),
                    ('ssd_gb', 'volume_ssd_gb'))

# The columns of the resources table, after the project and its type.
# The figures under them are every region added together.
RESOURCE_TOTALS_HEADERS = ('USERS', 'ZONES', 'INSTANCES', 'VCPUS',
                           'MEMORY (GiB)', 'EPHEMERAL (GiB)', 'VOLUMES',
                           'SNAPSHOTS', 'VOLUME (GiB)', 'IMAGES')

# What a quota on a volume type means, said under the quotas of a pdf
# where the project has one. Cinder counts a gigabyte on an ssd volume
# against the type's quota and against the overall storage quota both,
# so the two are not an allowance each, and a reader who adds them up
# has twice the storage the project may hold.
QUOTA_TYPE_NOTE = ('SSD storage is part of the storage quota, not an '
                   'allowance beside it: a gigabyte of SSD counts '
                   'against both.')

# Quotas that belong to a volume type, as quota key -> type name.
# Cinder reports one of these for every project whether or not it may
# use the type, so the quota says nothing on its own and is reported
# only where the project may use the type. A type is not public in
# every region: mass-storage-ssd is open to all in the test region and
# granted project by project in production.
QUOTA_VOLUME_TYPE = {'gigabytes_mass-storage-ssd': 'mass-storage-ssd'}

# How many api requests to have in flight at once. The report spends
# nearly all of its time waiting for answers rather than computing, so
# the limit is how many answers the cloud will produce in parallel,
# not anything local.
#
# It is not worth tuning. Telemetry is what reaches it, with one
# request per metric and region, and taking it from 4 to 12 on a 23
# instance project - three passes of its nine requests down to one -
# left the report the same length to within the spread of repeating a
# single setting. Every one of these requests has gnocchi aggregate
# every resource of the project, so the work is the same however it is
# spread, and a request slows by about what the saved pass gains. What
# made this collection fast was asking 9 times instead of 290, not how
# deeply the 9 overlap. Eight is the lower of two equal numbers: the
# same report for half the load on one service at any moment.
MAX_WORKERS = 8

# Telemetry. The nrec-telemetry archive policy keeps 10 minute points
# for 30 days, hourly points for a year and daily points for ten, and
# offers the 'mean' and 'rate:mean' aggregations.
TELEMETRY_DAYS = 30

# Number of time buckets every series is averaged into. Fixed rather
# than taken from the terminal, so that the collected data, and
# therefore --format json, does not depend on how wide the window is.
TELEMETRY_BUCKETS = 120

# How long one telemetry request may take, as the (connect, read)
# seconds requests takes. himlarcli sets no timeout at all, which
# leaves a region whose metric api cannot be reached from here to the
# kernel: it spends over two minutes on syn retries before the request
# fails, once per request, and a report of two regions then takes
# minutes to say nothing about one of them. Connecting is quick or not
# at all; reading is patient, since the server aggregates every
# resource of the project before it answers.
TELEMETRY_TIMEOUT = (5, 120)

# How many instances one telemetry request covers. Gnocchi
# aggregates every resource the search finds before it answers
# anything, so what a project holds decides how long a request takes
# and how large its answer is - and a project of several hundred
# disks holds more than a gateway in front of gnocchi will wait for:
# what such a project reported was a 504 whose body was apache's own
# error page. Asked for a slice of its instances at a time, each
# request is a fraction of the work and its answer a fraction of the
# memory, and a project that fits in one slice is asked the way it
# always was.
TELEMETRY_CHUNK = 12

# How many requests one metric and region may be split into, however
# many instances a project runs. What made this collection fast was
# asking 9 times instead of 290, and a project of 200 instances asked
# about twelve at a time would be back to asking 17 times per metric.
# Past this many slices the slices grow instead, so that the requests
# stay few and each stays a fraction of the whole.
TELEMETRY_CHUNKS = 8

# What a failure is answered with where the answer is a page rather
# than a sentence. A gnocchi that fails says what it was: a metric it
# does not keep, a token it would not take. A gateway in front of one
# that did not answer in time says it in markup - apache's 504 is a
# seven line html document - and all of it ends up in the sentence the
# report prints about the region.
FAILURE_MARKUP = re.compile(r'<\s*(?:!doctype|html|head|body|h1|p)\b',
                            re.IGNORECASE)

# The gnocchi answers that mean 'asked, and there is nothing': a
# metric or a resource type the region does not keep. 'memory.usage'
# is the everyday one - it is only there where the guest reports it -
# and a chart with nothing in it is the right report of that.
#
# Any other failure means the region was never asked: a connection
# refused or timed out, a server that broke, a token it would not
# take. The charts are then drawn from the regions that did answer,
# and the report has to say which region is missing from them rather
# than leave a project to read a half report as the whole of its use.
TELEMETRY_ANSWERED = (gnocchi_exceptions.NotFound,
                      gnocchi_exceptions.BadRequest)

# The states a resource can be in where it holds its quota without
# doing anything with it: an instance that is not running is still
# counted against cores and ram, and a volume attached to nothing
# against gigabytes. Worth reporting, since both are paid for in quota
# and neither shows up as use anywhere else in the report.
# Held against the kind the resource is, since the same word means
# different things of different kinds: a volume that is 'available' is
# attached to nothing, where a snapshot that is 'available' is simply
# a snapshot that was taken.
DORMANT_STATES = {'instances': ('SHUTOFF', 'SUSPENDED', 'PAUSED', 'SHELVED',
                                'SHELVED_OFFLOADED'),
                  'volumes': ('available',)}

# What each kind of dormant resource is said to be, and what it holds
# while it is, as key -> (state, what it holds).
DORMANT_NOTES = (('instances', 'not running', 'vCPU and memory quota'),
                 ('volumes', 'attached to nothing', 'storage quota'))

# An instance that averaged less than this much of the vcpus it was
# given, over the whole period, is reported as idle. Two percent of a
# vcpu is a machine running an idle operating system and nothing else.
TELEMETRY_IDLE_RATIO = 0.02

# How many idle instances the note names in the line itself. Past this
# many the line counts them and the names are listed one to a line
# instead: a project running thirty instances that are all but idle
# would otherwise turn the note into a paragraph that has to be read
# to the end to find out which instances it means.
TELEMETRY_IDLE_INLINE = 3

# What the per instance figures are, in the words both renderings use.
# A figure there is one number for the whole period, and a reader who
# takes it for a reading at the end of the period, or for a total,
# reads the table wrong. The terminal says it in the table title, the
# pdf in the caption: a pdf heading is a line in the table of contents
# as well, and stays the two words that belong there.
INSTANCE_AVERAGED = 'averaged over the period'

# The resource hours the report shows, in the printed order, as
# (key, label). An hour here is an hour the project held the resource,
# whether or not it did anything with it, which is what nova counts
# and what the charts above cannot say.
USAGE_ROWS = (('hours', 'Instance hours'),
              ('vcpu_hours', 'vCPU hours'),
              ('memory_gib_hours', 'Memory GiB hours'),
              ('disk_gib_hours', 'Disk GiB hours'))

# How full a quota has to be for the report to say so in words rather
# than leave the reader to notice the percentage.
QUOTA_NEARLY_FULL = 0.9

# Stands in for a figure where nothing was measured. Not a zero: a
# zero is a measurement, and this is the absence of one.
NO_FIGURE = '\u2013'

# The months --month takes, in order. A value is matched on its first
# three letters, which is enough to tell every month from every other,
# so that 'sep', 'september' and 'September' all name the same month.
MONTH_NAMES = ('january', 'february', 'march', 'april', 'may', 'june',
               'july', 'august', 'september', 'october', 'november',
               'december')
MONTH_SHORTEST = 3

# What one --days value may be: a count on its own, or a range of
# counts written low-high or low..high. Either end may be negative,
# which is a date already past - argparse reads a value that starts
# with a minus as an option of its own unless it is joined to the
# option with =, as the help for --days says.
DAYS_VALUE = re.compile(r'^(-?\d+)(?:\s*(?:\.\.|-)\s*(-?\d+))?$')

# The widest range --days expands, in days. Ten years either side of
# an end date is already further than a reminder reaches, and a range
# wider than that is a typo rather than a window - one that would
# otherwise build a set of millions to look a single count up in.
DAYS_WIDEST = 3660

# Joins the two ends of a period, as a range takes: an en dash, and
# not the hyphen of a compound word. The dot separates two clauses of
# a headline, where a dash would be read as part of a date range.
PERIOD_DASH = '\u2013'
CLAUSE_DOT = '\u00b7'

# Marks one name in a list set under the line that counts them.
BULLET = '\u2022'

# What the telemetry collects, as series key -> (resource type, metric,
# aggregation, unit, conversion). The conversion turns one raw gnocchi
# value into the unit, given the collection interval: a gauge ignores
# the interval, a rate divides by it.
#
# 'cpu' is cumulative cpu time in nanoseconds, so the rate aggregation
# turns it into cpu time spent per collection interval, and dividing by
# that interval gives cores busy. See pick_granularity() for why the
# interval is not the granularity the points are read at. The four byte
# counters work the same way, and a negative rate - a counter reset on
# an instance rebuilt or migrated, or a device reattached - is reported
# as idle rather than left to cancel out another instance.
#
# The three memory metrics are three different quantities, not fallbacks
# for one another: 'memory' is what the flavor allocated,
# 'memory.resident' is what the instance occupies on the hypervisor, and
# 'memory.usage' is what the guest reports using. All are in MiB.
#
# disk.device.* and network.* are not on the instance resource:
# ceilometer keeps one gnocchi resource per disk and per interface.
INSTANCE_TYPE = 'instance'
DISK_TYPE = 'instance_disk'
NETWORK_TYPE = 'instance_network_interface'

def gauge(scale=1.0):
    """A gauge is reported as it is measured, give or take a unit."""
    return lambda value, _interval: value * scale

def rate(scale=1.0):
    """A rate is per collection interval, so it is divided by it."""
    return lambda value, interval: max(value, 0.0) * scale / interval

SERIES = {
    'cpu': (INSTANCE_TYPE, 'cpu', 'rate:mean', 'cores', rate(1 / 1e9)),
    'vcpus': (INSTANCE_TYPE, 'vcpus', 'mean', 'vcpus', gauge()),
    'memory_resident': (INSTANCE_TYPE, 'memory.resident', 'mean', 'GiB',
                        gauge(1 / 1024)),
    'memory_allocated': (INSTANCE_TYPE, 'memory', 'mean', 'GiB',
                         gauge(1 / 1024)),
    'memory_usage': (INSTANCE_TYPE, 'memory.usage', 'mean', 'GiB',
                     gauge(1 / 1024)),
    'disk_read': (DISK_TYPE, 'disk.device.read.bytes', 'rate:mean', 'B/s',
                  rate()),
    'disk_write': (DISK_TYPE, 'disk.device.write.bytes', 'rate:mean', 'B/s',
                   rate()),
    'network_in': (NETWORK_TYPE, 'network.incoming.bytes', 'rate:mean', 'B/s',
                   rate()),
    'network_out': (NETWORK_TYPE, 'network.outgoing.bytes', 'rate:mean',
                    'B/s', rate())}

# Which series each --telemetry group collects.
GROUP_SERIES = {'cpu': ('cpu', 'vcpus'),
                'memory': ('memory_resident', 'memory_allocated',
                           'memory_usage'),
                'disk': ('disk_read', 'disk_write'),
                'network': ('network_in', 'network_out')}

# The resource attribute that names the instance a resource belongs to,
# which is what each resource type's series are grouped by. An instance
# is its own resource, a disk and an interface carry the instance they
# are attached to.
GROUPBY = {INSTANCE_TYPE: 'id',
           DISK_TYPE: 'instance_id',
           NETWORK_TYPE: 'instance_id'}

# The attribute that names the device a per device resource is, asked
# for beside the instance it belongs to so that one request answers
# per disk as well as per instance. Ceilometer records the libvirt
# target in 'name': 'sda' for a disk, 'tapb8e16df8-d5' for an
# interface. An instance is its own resource and has no device.
DEVICE_ATTRIBUTE = {DISK_TYPE: 'name', NETWORK_TYPE: 'name'}

# The series the per instance table splits by device: an instance's
# own line reads its root disk, and a line under it reads one disk
# attached to it. Interfaces are collected per device the same way but
# are not split in the table - nearly every instance has one, and a
# tap device is not a name a reader would know it by.
SPLIT_SERIES = ('disk_read', 'disk_write')

# Cinder reports where a volume is attached as a path, and gnocchi
# keeps the bare device: '/dev/sdb' is 'sdb'.
DEVICE_PREFIX = '/dev/'

# What a disk is called where it reported measures and nothing is
# attached at it now. A device name is a position and not an identity:
# gnocchi keeps the disk of a volume that has since been detached, and
# on a kubernetes worker, where a volume follows the pod that claims
# it, there are a good many of those. The line is worth printing - the
# instance did that reading and writing - but the volume that was
# there cannot be named: a gnocchi disk carries the instance and the
# device and no volume, and cinder keeps no history of where a volume
# used to be.
DISK_UNATTACHED = 'no longer attached'

# How much of an id is enough to find a volume by in a listing that
# carries the whole of it.
ID_SHORT = 8

# Byte rates are collected in B/s and converted when drawn, since which
# unit reads well depends on how busy the project is. Largest first.
BYTE_UNITS = ((1024 ** 3, 'GiB/s'), (1024 ** 2, 'MiB/s'),
              (1024, 'KiB/s'), (1, 'B/s'))

# Which collected series is drawn as a ceiling over which chart.
CHART_CEILINGS = {'cpu': 'vcpus', 'memory_resident': 'memory_allocated'}

# What a chart without a ceiling series compares its use against, as
# chart -> (label, telemetry field, scale). A snapshot of the flavors
# of the instances running now, so only a fallback.
CHART_SNAPSHOTS = {'cpu': ('allocated vcpus', 'allocated_vcpus', 1.0),
                   'memory_resident': ('allocated GiB',
                                       'allocated_memory_mib', 1 / 1024)}

# The charts the telemetry draws, in order, as
# (group name, title, series), each series being (label, key, style).
# The group names are what --telemetry takes.
#
# A chart with two series draws them against one another, the first
# above the axis and the second below it, on one shared scale. Read
# against write, and in against out, are one traffic seen from two
# ends, and drawn this way they are one shape to read rather than two
# charts to hold side by side in the head.
TELEMETRY_CHARTS = (
    ('cpu', 'CPU', (('', 'cpu', 'cyan'),)),
    ('memory', 'Memory', (('', 'memory_resident', 'magenta'),)),
    ('disk', 'Disk', (('read', 'disk_read', 'green'),
                      ('write', 'disk_write', 'cyan'))),
    ('network', 'Network', (('in', 'network_in', 'blue'),
                            ('out', 'network_out', 'magenta'))))
TELEMETRY_GROUPS = tuple(group for group, _title, _series in TELEMETRY_CHARTS)

# Chart geometry. The columns are drawn with the eighth-height block
# glyphs, so a row is worth eight steps of resolution.
CHART_HEIGHT = 8
CHART_MAX_WIDTH = 120
CHART_BLOCKS = ' ▁▂▃▄▅▆▇█'

# Glyph and style for a reference line drawn over a chart, such as the
# vcpus the project has allocated above its cpu use.
CHART_CEILING = '┄'
CEILING_STYLE = 'yellow'

# How the terminal says what the pdf says with a css class of the same
# name: a figure worth a second look, and one worth acting on.
TONE_STYLES = {'warn': 'yellow', 'alarm': 'bold red'}

# Glyphs for a chart of two series. A cell is filled whole, or by half
# from the side the axis is on. Not the eighth-height blocks a single
# series is drawn with: those only fill upward from the bottom of a
# cell, and the characters that fill downward from the top in eighths
# are missing from most terminal fonts.
PAIR_FULL = '█'
PAIR_UP = '▄'
PAIR_DOWN = '▀'

# Rows each series of a paired chart gets. Two steps to a row, so the
# chart stands as tall as a single series one and each of its series
# resolves to eight steps where a single series resolves to sixty four.
PAIR_HEIGHT = CHART_HEIGHT // 2

# The bar a quota is drawn as in the terminal: how wide it is, and the
# glyphs for the part in use and the part still free.
QUOTA_BAR_WIDTH = 20
QUOTA_BAR_USED = '█'
QUOTA_BAR_FREE = '░'

# PDF output. The template lives beside the parser config rather than
# in this file, so that the layout can be changed without touching
# python.
PDF_TEMPLATE = 'config/templates/report2.html.j2'

# The logo on the front page and the mark that runs in the header of
# every page, both drawn dark for the white page they sit on. Paths
# relative to the repo, which is what the template is given as its
# base url. A report is still a report without them, so a missing file
# leaves the page without one rather than stopping the run.
PDF_LOGO = 'config/graphics/nrec-horizontal_dark.svg'
PDF_MARK = 'config/graphics/nrec-logo-only.svg'

# The sections the pdf is divided into, in order, as (key, title).
# Everything the report holds belongs to one of them. A section with
# nothing in it is left out and the rest are renumbered, so the numbers
# in the table of contents always run 1, 2, 3 with no gap where a
# section the project has nothing for would have been.
PDF_SECTIONS = (('info', 'Key information'),
                ('telemetry', 'Telemetry'),
                ('lists', 'Resource lists'))

# What the key information counts, as key -> label, and which of them
# is not a regional resource. Instances first: it is what a reader
# looks for, and the rest are read against it.
PDF_RESOURCE_ROWS = (('instances', 'Instances'),
                     ('volumes', 'Volumes'),
                     ('snapshots', 'Snapshots'),
                     ('images', 'Images'),
                     ('zones', 'DNS zones'))
PDF_GLOBAL_RESOURCES = ('zones',)

# How near its end date a project has to be for the pdf to say so in
# the colour of a warning rather than in passing.
PDF_EXPIRY_SOON = 30

# Page geometry of a plot, in the svg's own user units. The svg is
# scaled to the column by css, so these only set the aspect ratio and
# how fine the line is relative to it.
PLOT_WIDTH = 720
PLOT_HEIGHT = 150

# Print colours for the chart series. The terminal styles are rich
# names chosen for a dark background, which do not transfer to paper.
PLOT_COLOURS = {'cyan': '#0b7285',
                'magenta': '#862e9c',
                'green': '#2b8a3e',
                'blue': '#1864ab'}
CEILING_COLOUR = '#e8a33d'

# How a column is set in the pdf. A column not named here wraps on word
# boundaries, which is what a name, an owner or an image wants. 'id'
# may break anywhere, since a uuid offers nowhere to break; the rest
# are short values that read wrong when split over two lines.
PDF_COLUMN_CLASS = {'id': 'id', 'volume': 'id',
                    'size': 'nowrap', 'status': 'nowrap',
                    'region': 'nowrap', 'flavor': 'nowrap',
                    'type': 'nowrap', 'created': 'nowrap',
                    'ipv4': 'nowrap', 'ipv6': 'nowrap'}

# Above this many columns a table is given landscape pages of its own.
# The instance table is nine columns wide with a uuid among them, and
# squeezing that into portrait costs more in hyphenation than a change
# of orientation costs the reader.
PDF_WIDE_COLUMNS = 7

# Geometry and colours of a quota pie, in the svg's own user units. The
# svg is scaled to its column by css, so the size only sets how fine
# the outline is relative to the pie.
PIE_SIZE = 100
PIE_RADIUS = 46
PIE_USED_COLOUR = '#1864ab'
# A pie of a quota that is running out is filled in the colour of its
# warning, so that the page shows where to look before it is read.
PIE_TONE_COLOURS = {'warn': '#b26a00', 'alarm': '#b02a37'}
PIE_FREE_COLOUR = '#dde3ea'
PIE_EDGE_COLOUR = '#b9c2cc'

# How far above the measured peak a ceiling may be and still be drawn,
# and have the chart scaled to it. A project using 2 of its 40
# allocated vcpus is the common case, and scaling that to the ceiling
# leaves the use as a flat sliver along the bottom with seven eighths
# of the chart given over to empty headroom. At 4 the ceiling appears
# once the peak reaches a quarter of it, which is where seeing the
# headroom is worth more than seeing the shape of the use.
CEILING_MAX_RATIO = 4.0

# What the enddate and quarantine actions send, and to whom. The bcc
# is the archive every notification is copied to, and the from address
# is what --from overrides.
MAIL_FROM = 'support@nrec.no'
MAIL_BCC = 'iaas-logs@usit.uio.no'
ATTACHMENT_NAME = 'resources.txt'

# How wide the attached report is written. A mail client has no width
# to ask for, and the instances table is the widest thing the report
# prints: narrower than this and a uuid or an address wraps.
ATTACHMENT_WIDTH = 200

# How long a project stays in quarantine before it is deleted. The
# notifications count down to the deletion, and bin/enddate-delete.sh
# asks for the projects that have been there this long.
QUARANTINE_DAYS = 90

# What marks a project as being in quarantine over its end date, and
# the tag that says which day it went in.
QUARANTINE_TAGS = ['quarantine_active', 'quarantine type: enddate']
QUARANTINE_DATE_TAG = re.compile(r'^quarantine date: (\d\d\d\d-\d\d-\d\d)$')

def make_console():
    """
    Build the console the report is printed on. Rich falls back to 80
    columns when it cannot ask the terminal for a size, which wraps the
    wider resource tables into something unreadable as soon as the
    output is piped or redirected, so give it a generous width in that
    case. An explicit COLUMNS still wins, so the width can be set for
    a pipe too.
    """
    if sys.stdout.isatty() or os.environ.get('COLUMNS'):
        return Console(highlight=False)
    return Console(highlight=False, width=REDIRECT_WIDTH)

console = make_console()

#---------------------------------------------------------------------
# Main functions
#---------------------------------------------------------------------
def action_project():
    """
    Report a single project. The report is collected in full before
    anything is printed, so that a failure half way through does not
    leave a half written table behind, and so that the json output is
    one object rather than a stream of fragments.
    """
    check_nested_format()
    check_period_options()
    # Before the project lookup, so that a misspelled group fails at
    # once rather than after the first round of api calls.
    groups = telemetry_groups() if options.telemetry is not None else []
    period = telemetry_period() if groups else None
    project = kc.get_project_by_name(project_name=options.project)
    if not project:
        himutils.fatal(f'no project found with name {options.project}')
    # A pdf always reports the quotas: it is read away from a terminal
    # by someone who cannot ask for them again.
    report = collect_project(project, groups,
                             verbose=options.verbose,
                             quotas=options.quota or bool(options.pdf),
                             period=period)
    if options.pdf:
        output_pdf(report, options.pdf)
        return
    if options.format == 'json':
        print(json.dumps(report, indent=2))
        return
    output_project(report)

def check_period_options():
    """
    Refuse the options that set the telemetry period when they cannot
    be acted on, before any api call is made.

    For the project action they only mean anything with --telemetry,
    which the mail action always reports and so does not ask for.
    """
    given = period_options_given()
    if given and options.telemetry is None:
        himutils.fatal(f"the period set by {' and '.join(given)} is only "
                       'reported with --telemetry, which was not given')
    check_period_mixing(given)

def period_options_given():
    """Which of the options that set the period the run gave."""
    return [name for name, value in (('--month', options.month),
                                     ('--year', options.year),
                                     ('--start', options.start),
                                     ('--end', options.end))
            if value is not None]

def check_period_mixing(given):
    """
    Refuse a period set twice over.

    It is either named by the calendar or given outright, not both:
    --month and --start would otherwise have to be ranked against one
    another, and whichever lost would be ignored in silence.
    """
    named = [name for name in given if name in ('--month', '--year')]
    outright = [name for name in given if name in ('--start', '--end')]
    if named and outright:
        himutils.fatal('the period is set twice over, by '
                       f"{' and '.join(named)} and by "
                       f"{' and '.join(outright)}, use the one or the other")

def action_list():
    """
    Report every project the same way the project action reports one.

    --verbose lists every resource of every project, which is a great
    deal of output; without it each project is its metadata and a
    count of what it holds per region. --type narrows the listing to
    one kind of project.
    """
    check_nested_format()
    output_project_reports(listed_projects())

def action_user():
    """
    Report the projects one user is in, the way the project action
    reports one of them.

    --admin narrows the listing to the projects the user runs rather
    than is merely a member of. Without it every project says which of
    the two it is, since that is the question being asked of a user.
    """
    check_nested_format()
    if not kc.is_valid_user(email=options.user, domain=options.domain):
        himutils.fatal(f'{options.user} is not a valid user, check the '
                       'spelling and the case')
    found = kc.get_user_objects(email=options.user, domain=options.domain)
    projects = [project for project in found['projects'] or []
                if not options.admin
                or getattr(project, 'admin', None) == options.user]
    output_project_reports(projects, options.user)

def action_resources():
    """
    Report what every project holds as one row of figures each: who is
    in it, how many of each resource it has, and what they come to in
    compute and storage.

    The row is the point of the action, so it is the same row in every
    format: a table of the totals to read on a terminal, and the
    figures region by region in json and csv.
    """
    rows = [resource_row(project) for project in listed_projects()]
    if options.format == 'csv':
        output_csv(rows)
        return
    if options.format == 'json':
        print(json.dumps(rows, indent=2))
        return
    output_resource_rows(rows)

def check_nested_format():
    """Refuse csv for a report that is not a table of anything."""
    if options.format == 'csv':
        himutils.fatal('csv cannot represent a nested project report, use '
                       '--format json, or the resources action for a table')

def output_project_reports(projects, user=None):
    """
    Report a list of projects, one after another.

    Printed as it goes, since a listing of many projects takes a while
    to collect and a reader should not have to wait for the last of
    them; collected in full for json, which is one array and not a
    stream of objects.

    Given a user, each project also says what that user is to it.
    """
    reports = []
    for project in projects:
        report = collect_project(project, [], verbose=options.verbose,
                                 quotas=options.quota)
        if user:
            report['metadata']['membership'] = membership(project, user)
        if options.format == 'json':
            reports.append(report)
        else:
            output_project(report)
    if options.format == 'json':
        print(json.dumps(reports, indent=2))
        return
    console.print(f'{len(projects)} project(s)')

def membership(project, email):
    """What a user is to a project: the admin of it, or a member."""
    return 'admin' if getattr(project, 'admin', None) == email else 'member'

def listed_projects():
    """The projects an action reports on, narrowed by --type."""
    search = {} if options.type == 'all' else {'type': options.type}
    return kc.get_projects(**search)

def resource_row(project):
    """
    One project as a flat row of figures.

    Flat because the row is a line of a table or of a csv file: the
    region a figure belongs to is part of the name of the column, not
    a level of its own.
    """
    metadata = collect_metadata(project)
    users = collect_users(project)
    held = collect_holdings(project)
    row = {'project_name': metadata['name'],
           'project_id': metadata['id'],
           'project_type': metadata['type'],
           'project_org': metadata['org'],
           'project_admin': metadata['admin'],
           'project_contact': metadata['contact'],
           'project_created': metadata['created'],
           'project_enddate': metadata['enddate'],
           'project_description': metadata['description'],
           'num_users': len(users.get('user') or []),
           'num_superusers': len(users.get('superuser') or []),
           'num_object_users': len(users.get('object') or []),
           'num_zones': held['zones']}
    for key, column in RESOURCE_COLUMNS:
        for region, found in sorted(held['regions'].items()):
            row[f'{region}_{column}'] = found[key]
    return row

def collect_holdings(project):
    """
    Everything the project holds, region by region, in one round of
    requests.

    The listings are kept rather than counted and dropped, since the
    resources action reports what the instances come to in cpu and
    memory and what the volumes come to in storage, which only the
    resources themselves can say.
    """
    used = sorted(regions)
    designate_client()
    prewarm(used, cinder_client, glance_client, nova_client)
    jobs = [partial(list_zones, project)]
    for region in used:
        jobs += [partial(list_instances, region, project),
                 partial(list_volumes, region, project, True),
                 partial(list_snapshots, region, project),
                 partial(list_images, region, project)]
    found = iter(in_parallel(jobs))
    return {'zones': len(next(found)),
            'regions': {region: region_holdings(next(found), next(found),
                                                next(found), next(found))
                        for region in used}}

def region_holdings(instances, volumes, snapshots, images):
    """
    What one region's resources come to: how many of each, and how
    much compute and storage they add up to.

    The flavor of an instance that has lost its flavor counts as
    nothing rather than stopping the run, which is the one thing a
    report over every project in the cloud must not do.
    """
    return {'instances': len(instances),
            'vcpus': sum(int(instance.flavor.get('vcpus') or 0)
                         for instance in instances),
            'ram_mb': sum(int(instance.flavor.get('ram') or 0)
                          for instance in instances),
            'disk_gb': sum(int(instance.flavor.get('disk') or 0)
                           for instance in instances),
            'volumes': len(volumes),
            'hdd_gb': sum(volume.size for volume in volumes
                          if volume.volume_type != SSD_VOLUME_TYPE),
            'ssd_gb': sum(volume.size for volume in volumes
                          if volume.volume_type == SSD_VOLUME_TYPE),
            'snapshots': len(snapshots),
            'images': len(images)}

def action_enddate():
    """
    Report how long projects have left before their end date, or
    notify the people responsible for one that is nearly there.

    With --list the projects are printed one to a line, as the number
    of days and then the name; bin/enddate-enter-quarantine.sh reads
    that with awk, so the two columns stay as they have always been
    printed. --list on its own is every project with an end date,
    nearest first. Otherwise every project whose end date falls
    exactly --days away is mailed the template, with a listing of
    everything it holds attached.
    """
    days = notify_days()
    check_notify_options()
    today = midnight_today()
    if options.list and not days:
        for project, left in sorted(enddate_projects(today),
                                    key=lambda found: found[1]):
            print_countdown(left, project.name)
        return
    notify_found(enddate_projects(today), days, enddate_notice)

def enddate_notice(project, left):
    """What the mail about a coming end date says, and says it is."""
    return (f'[NREC] Project "{project.name}" expires in {left} days',
            {'project': project.name,
             'enddate': project_field(project, 'enddate'),
             'days': left},
            'enddate')

def action_mail():
    """
    Mail every project a report of the month it has just had.

    One mail for each project, to its admin and its contact, carrying
    the pdf report of the period: the project, its quotas, everything
    it holds, and what it used while the month lasted.

    Demo projects are left out, as are projects that are not enabled -
    a project in quarantine is being told about that instead - and so
    is any project that neither ran nor held anything at all, which
    has nobody to remind of anything.

    None of that applies to a project named with --project: naming one
    is asking for it to be mailed, and a test run that silently mailed
    nobody would teach the tester nothing. Every such project is said
    to be the exception it is.
    """
    check_period_mixing(period_options_given())
    check_template()
    # Before a single project is collected: a host that cannot make a
    # pdf cannot send any of these mails, and should say so at once.
    pdf_tools()
    period = mail_period()
    projects = mail_projects()
    if not confirm_mail(projects):
        return
    mailer, sent = None, 0
    for project in projects:
        report = collect_project(project, list(TELEMETRY_GROUPS),
                                 verbose=True, quotas=True, period=period)
        if used_nothing(report):
            if not options.project:
                print(f'Nothing to report for {project.name}')
                continue
            himutils.warning(f'{project.name} neither ran nor holds '
                             'anything, and is mailed only because '
                             '--project named it')
        mailer = mailer or notify_client()
        sent += mail_report(mailer, project, report, period)
    close_client(mailer)
    print(f'{sent} of {len(projects)} projects were mailed')

def action_quarantine():
    """
    Report the projects in quarantine and how long they have been
    there, or notify the people responsible that one is about to be
    deleted.

    --list prints the days and the name, which is what
    bin/enddate-delete.sh hands to awk before deleting each project in
    turn. --list on its own is every project in quarantine; with
    --days it is the ones that went into quarantine exactly that many
    days ago, which is also what a notifying run mails.
    """
    days = notify_days()
    check_notify_options()
    today = midnight_today()
    if options.list and not days:
        for project, since in quarantine_projects(today, days):
            print_countdown(since, project.name)
        return
    notify_found(quarantine_projects(today, days), days, quarantine_notice)

def quarantine_notice(project, since):
    """
    What the mail about a coming deletion says, and says it is.

    It counts down to the deletion rather than up from the start of
    the quarantine, which is the part the reader can still act on.
    """
    left = QUARANTINE_DAYS - since
    return (f'[NREC] Project "{project.name}" will be deleted in {left} days',
            {'project': project.name,
             'enddate': project_field(project, 'enddate'),
             'ago': since,
             'days': left},
            'quarantine')

#---------------------------------------------------------------------
# End date and quarantine
#
# The two actions the cron jobs in bin/ are built on: one counts the
# days to a project's end date, the other the days a project has spent
# in quarantine since. Both either print that count for a script to
# read or mail the people responsible for the project, and both attach
# a listing of everything the project holds to the mail they send.
#---------------------------------------------------------------------
def mail_period():
    """
    The period the monthly mail reports on.

    The month that has just ended, which is what a run at the start of
    a new one wants, unless the run names a period of its own.
    """
    if not period_options_given():
        options.month = 'previous'
    return telemetry_period()

def mail_projects():
    """
    The projects the monthly mail is for: the ones --project names, or
    every project the cloud holds that the reminder is meant for.

    A name that matches no project stops the run. A typo would
    otherwise mail nobody and look exactly like a month in which
    nothing happened.
    """
    if not options.project:
        return [project for project in kc.get_projects()
                if not mail_exclusion(project)]
    projects = []
    for name in split_values(options.project, '--project'):
        project = kc.get_project_by_name(name)
        if not project:
            himutils.fatal(f'no project found for {name}, '
                           'check the spelling and the case')
        exclusion = mail_exclusion(project)
        if exclusion:
            himutils.warning(f'{project.name} {exclusion}, and is mailed '
                             'only because --project named it')
        if project.id not in [found.id for found in projects]:
            projects.append(project)
    return projects

def mail_exclusion(project):
    """
    Why the monthly mail is not for this project, or nothing where it
    is.

    Demo projects keep a lifetime of their own and are left out, as
    they are everywhere else here. A project that is not enabled is in
    quarantine or on its way out of the cloud, and the mail about that
    is not this one.
    """
    if project_field(project, 'type') == 'demo':
        return 'is a demo project'
    if not project.enabled:
        return 'is not enabled'
    return None

def split_values(values, option):
    """
    Flatten a multi value option into a list of single values, given
    as separate arguments, comma separated, or by repeating the
    option. Every option here that takes more than one value takes all
    three, and comes through this. Repeats are dropped, and the order
    given is kept.

    An option that may be repeated holds one list per occurrence, so
    what arrives is a list of lists; one that may not holds a flat
    list, and a lone string is accepted too, so that the shape of the
    yaml is not a shape the caller has to know.
    """
    if isinstance(values, str):     # a lone value, not a list of them
        values = [values]
    flattened = []
    for value in values:
        for item in [value] if isinstance(value, str) else value:
            for part in item.split(','):
                part = part.strip()
                if part and part not in flattened:
                    flattened.append(part)
    if not flattened:
        himutils.fatal(f'no value given in {option}')
    return flattened

def confirm_mail(projects):
    """
    Ask before mailing anyone, unless the run says not to.

    --force is what a cron job passes. A dry run is not asked about,
    since it sends nothing. Named projects are named back, since there
    are few enough of them to read and they are the ones a mistake
    would be most immediate in; of a whole cloud only the count is
    worth printing, and even that is a ceiling, since a project with
    nothing to report is dropped after it has been collected.
    """
    if options.force or options.dry_run:
        return True
    if options.project:
        named = ', '.join(project.name for project in projects)
        return himutils.confirm_action(
            f'Send mail about {len(projects)} project(s): {named}?')
    return himutils.confirm_action(
        f'Send mail about (potentially) {len(projects)} projects?')

def used_nothing(report):
    """
    Whether a project had nothing whatever in the period.

    Nothing ran, so nova reports no hours for it, and it holds nothing
    now: no instance, volume, snapshot, image or zone. A project
    holding a volume and running nothing is not one of these - it is
    the very case the reminder is for.
    """
    usage = (report.get('telemetry') or {}).get('usage') or {}
    if any(amounts['hours'] for amounts in usage.values()):
        return False
    return not any(report.get(key) for key in
                   ('instances', 'volumes', 'snapshots', 'images', 'zones'))

def mail_report(mailer, project, report, period):
    """
    Mail one project its report of the period, with the pdf attached,
    and say whether it went out.
    """
    addressed = mail_addressing(project)
    if not addressed:
        return False
    mapping = mail_mapping(project, period)
    subject = Template(options.subject).safe_substitute(mapping)
    body = notify_body(mapping)
    msg = Mail.create_mail_with_pdf_attachment(subject, body,
                                               render_pdf(report),
                                               pdf_name(project, period),
                                               addressed['from'],
                                               addressed['cc'])
    mailer.send_mail(addressed['to'], msg, addressed['from'],
                     addressed['cc'], msgid='report')
    print_sent(addressed, subject, body)
    return True

def mail_mapping(project, period):
    """What the subject and the body of the monthly mail can name."""
    return {'project': project.name,
            'period': period_phrase(*period),
            'enddate': project_field(project, 'enddate'),
            'admin': project_field(project, 'admin'),
            'contact': project_field(project, 'contact')}

def pdf_name(project, period):
    """
    The name the report is attached under: the project and the month
    it covers. Anything a file name has no business carrying is
    replaced, since the name comes from the project.
    """
    name = re.sub(r'[^A-Za-z0-9._-]', '_', project.name)
    return f"{name}-{period[0].strftime('%Y-%m')}.pdf"

def notify_found(found, days, notice):
    """
    Walk what an action found, and report the projects whose count of
    days is one of the counts asked for.

    Printed for a script to read with --list, and otherwise mailed to
    the people responsible for the project, with the mail built by the
    action's own notice().
    """
    mailer = None
    for project, count in found:
        if count not in days:
            continue
        if options.list:
            print_countdown(count, project.name)
            continue
        # The client is built on the first mail and not before: a run
        # that matches nothing opens no connection at all.
        mailer = mailer or notify_client()
        notify_project(mailer, project, *notice(project, count))
    close_client(mailer)

def notify_days():
    """
    The days named by --days, as whole numbers.

    A value that is neither a number nor a range of them is refused
    before a single project is fetched: a cron job that quietly
    notified nobody would be worse than one that failed. A number
    named twice, on its own or by a range it falls inside, is one
    number, where the original notified such a project twice over.

    No --days at all is no day in particular, which only --list is
    allowed to mean; check_notify_options() refuses the rest.
    """
    if not options.days:
        return set()
    days = set()
    for value in split_values(options.days, '--days'):
        days |= day_counts(value)
    return days

def day_counts(value):
    """
    The counts one --days value names: a count on its own, or every
    count from one end of a range to the other, both ends included.

    A range is read as the span between its ends rather than as a
    direction, so that '-1--30' is the same window as '-30--1': there
    is only one thing either can mean, and the order the ends of a
    stretch of days come to mind in is not always low first.
    """
    found = DAYS_VALUE.match(value)
    if not found:
        himutils.fatal(f"'--days {value}' is not a number of days, nor a "
                       'range of them written as 90-100 or 90..100')
    first = int(found.group(1))
    last = int(found.group(2) if found.group(2) is not None else first)
    first, last = min(first, last), max(first, last)
    if last - first >= DAYS_WIDEST:
        himutils.fatal(f"'--days {value}' spans {last - first + 1} days, "
                       f'which is wider than the {DAYS_WIDEST} this option '
                       'reports on')
    return set(range(first, last + 1))

def check_notify_options():
    """
    Refuse a run that cannot notify anyone, before the api is asked
    for a single project.

    The template is read here as well as sent, so that a path that is
    wrong - or a template deployed to the wrong place - stops the run
    at once rather than after every project has been collected.
    """
    if options.list:
        return
    if not options.days:
        himutils.fatal("Option '--days' is required when sending mail")
    check_template()

def check_template():
    """
    Refuse a mail template that is not there, before the api is asked
    for a single project.

    A path that is wrong, or a template deployed to the wrong place,
    then stops the run at once rather than after every project has
    been collected.
    """
    if not options.template:
        himutils.fatal("Option '--template' is required when sending mail")
    if not os.path.isfile(himutils.get_abs_path(options.template)):
        himutils.fatal('no mail template at '
                       f'{himutils.get_abs_path(options.template)}')

def midnight_today():
    """
    Today at midnight, by the local clock.

    Both actions count whole days against dates that were written down
    as dates - the end date of a project, and the day it went into
    quarantine - so the time of day is set to the start of the day and
    then left out of it.
    """
    return datetime.combine(date.today(), datetime.min.time())

def print_countdown(days, name):
    """
    One line of a listing: the count of days, then the project.

    Printed plainly and to a fixed width because the scripts in bin/
    read these lines with awk, and because a project name is not for
    the console to wrap.
    """
    print(f'{days:<4} {name}')

def project_field(project, name):
    """
    One metadata field of a project, or the string 'None'.

    The string and not nothing: it is what the mail templates print
    for a project that has no end date, and what the report has always
    put there.
    """
    return getattr(project, name, 'None')

def enddate_projects(today):
    """
    Every project with an end date, and the days left until it.

    Demo projects keep their own lifetime and are left out, and so are
    projects already in quarantine, which the quarantine action
    reports on instead. The cheap checks come first, so that the tag
    lookup - one api call for each project in the cloud - is only made
    for a project that can still match.
    """
    for project in kc.get_projects():
        if project_field(project, 'type') == 'demo':
            continue
        enddate = project_enddate(project)
        if not enddate:
            continue
        if kc.check_project_tag(project.id, 'quarantine_active'):
            continue
        yield project, (enddate - today).days

def project_enddate(project):
    """
    The end date of a project, or nothing when it has none.

    A date that cannot be read is reported and the project passed
    over. The original stopped the whole run on one unreadable date,
    which in a cron job means the projects after it are never looked
    at.
    """
    value = project_field(project, 'enddate')
    if value == 'None':
        return None
    try:
        return datetime.strptime(value, '%Y-%m-%d')
    except ValueError:
        himutils.error(f'Unreadable enddate for project {project.name}: '
                       f'{value}')
        return None

def quarantine_projects(today, days):
    """
    Every project in quarantine over its end date, and the days it has
    been there.

    Keystone does the filtering where it can: a project has to carry
    both quarantine tags, and when days are named it has to carry the
    date tag of one of them. A project that is still enabled has the
    tags of a quarantine it is not in, which is worth saying out loud.
    """
    search = {'tags': QUARANTINE_TAGS}
    if days:
        search['tags_any'] = [
            'quarantine date: '
            f"{(today - timedelta(days=day)).strftime('%Y-%m-%d')}"
            for day in sorted(days)]
    for project in kc.get_projects(**search):
        if project_field(project, 'type') == 'demo':
            continue
        if project.enabled:
            himutils.warning(f'Project {project.name} has quarantine tags '
                             'but is enabled')
            continue
        entered = quarantine_entered(project)
        if not entered:
            continue
        yield project, (today - entered).days

def quarantine_entered(project):
    """
    The day a project went into quarantine, read from its tags.

    One tag holds it, and a project carrying none or several of them
    is reported and passed over rather than guessed about.
    """
    dated = [QUARANTINE_DATE_TAG.match(tag)
             for tag in kc.list_project_tags(project.id)]
    dated = [match for match in dated if match]
    if len(dated) > 1:
        himutils.error(f'Too many quarantine dates for project '
                       f'{project.name}')
        return None
    if not dated:
        himutils.error(f'No quarantine date for project {project.name}')
        return None
    return datetime.strptime(dated[0].group(1), '%Y-%m-%d')

def notify_client():
    """
    The mail client, built once for a run that has something to send.

    Once, and only when the first mail is about to go out: report.py
    built one for every project it considered - two, in the enddate
    action - each opening an smtp connection that was never closed,
    and it built them for a run that was only listing projects.
    """
    return himutils.get_client(Mail, options, logger)

def close_client(mailer):
    """Hang up, if a connection was ever opened."""
    if mailer:
        mailer.close()

def notify_project(mailer, project, subject, mapping, msgid):
    """
    Mail the admin of one project, with a listing of everything it
    holds attached, and the contact in copy.
    """
    addressed = mail_addressing(project, MAIL_BCC)
    if not addressed:
        return
    body = notify_body(mapping)
    msg = Mail.create_mail_with_txt_attachment(subject, body,
                                               resource_attachment(project),
                                               ATTACHMENT_NAME,
                                               addressed['from'],
                                               addressed['cc'],
                                               addressed['bcc'])
    mailer.send_mail(addressed['to'], msg, addressed['from'],
                     addressed['cc'], addressed['bcc'], msgid=msgid)
    print_sent(addressed, subject, body)

def mail_addressing(project, bcc=None):
    """
    Who a mail about one project goes to: the admin, with the contact
    in copy where there is one.

    Nobody at all when the project has no admin, which is reported:
    there is no one to tell, and the address 'None' is not a person.
    """
    admin = project_field(project, 'admin')
    if admin == 'None':
        himutils.error(f'No admin to notify for project {project.name}')
        return None
    contact = project_field(project, 'contact')
    return {'to': admin,
            'cc': contact if contact != 'None' else None,
            'bcc': bcc,
            'from': options.fromaddr or MAIL_FROM}

def print_sent(addressed, subject, body):
    """
    Say that a mail went out, or, for a dry run, print the one that
    did not, so that what a cron job would have sent can be read
    first.
    """
    if not options.dry_run:
        print(f"Spam sent to {addressed['to']}")
        return
    print(f"Did NOT send spam to {addressed['to']};")
    print(f'Subject: {subject}')
    print(f"To: {addressed['to']}")
    if addressed['cc']:
        print(f"Cc: {addressed['cc']}")
    if addressed['bcc']:
        print(f"Bcc: {addressed['bcc']}")
    print(f"From: {addressed['from']}")
    print('---')
    print(body)

def notify_body(mapping):
    """
    The text of the mail, from the template the run was given.

    A template asking for something this action does not know is a
    deployment mistake, and is reported as one rather than as a
    traceback over a KeyError.
    """
    try:
        body = himutils.load_template(inputfile=options.template,
                                      mapping=mapping, log=logger)
    except KeyError as exc:
        himutils.fatal(f'the mail template {options.template} asks for '
                       f'${exc.args[0]}, which this report does not provide')
    if body is None:
        himutils.fatal(f'could not read the mail template {options.template}')
    return body

def resource_attachment(project):
    """
    The listing of everything a project holds, as plain text for the
    attachment.

    It is the report of the project action with --verbose, and nothing
    else: what the project has and what state it is in. No quotas and
    no telemetry, which answer questions the reader of a notice about
    an end date is not asking.
    """
    # The blank lines the report opens and closes with set it off
    # from a prompt, which a file has none of.
    return render_report(collect_project(project, [], verbose=True,
                                         quotas=False)).strip('\n') + '\n'

def render_report(report):
    """
    A project report as plain text, for something other than a
    terminal to read.

    Printed by the same functions the terminal output goes through, so
    that the attachment and the report an operator reads cannot drift
    apart, but onto a console of its own: a width of its own, since
    there is no terminal here to take one from, and no escape codes at
    all, since what reads this is a mail client.
    """
    global console  # pylint: disable=global-statement
    terminal = console
    console = Console(file=StringIO(), width=ATTACHMENT_WIDTH,
                      color_system=None, highlight=False, emoji=False)
    try:
        output_project(report)
        return console.file.getvalue()
    finally:
        console = terminal

#---------------------------------------------------------------------
# Resource listings
#
# One function per listing the report makes, so that the counts and the
# tables ask for the same thing, and so that a listing can be handed to
# in_parallel() as a job of its own.
#---------------------------------------------------------------------
def list_zones(project):
    """The dns zones of a project. Designate is not region aware."""
    logger.debug('=> list dns zones')
    return designate_client().list_project_zones(project.id)

def list_volumes(region, project, detailed=False):
    """The volumes of a project in one region."""
    logger.debug(f'=> list volumes in region {region}')
    return cinder_client(region).get_volumes(
        detailed=detailed, search_opts={'project_id': project.id})

def list_snapshots(region, project, detailed=False):
    """
    The volume snapshots of a project in one region. An empty list
    where cinder could not be asked, which it logs: a snapshot count
    that cannot be had is better left out of the report than reported
    as a failure of the whole of it.
    """
    logger.debug(f'=> list snapshots in region {region}')
    return cinder_client(region).get_snapshots(
        detailed=detailed, search_opts={'project_id': project.id}) or []

def list_images(region, project):
    """
    The private images owned by a project in one region. Public and
    shared images are left out, since they are not the project's own.
    """
    logger.debug(f'=> list images in region {region}')
    return glance_client(region).find_image(
        filters={'owner': project.id, 'visibility': 'private'})

def list_instances(region, project):
    """The instances of a project in one region."""
    logger.debug(f'=> list instances in region {region}')
    return project_instances(region, project.id)

def list_usage(region, project, period):
    """
    What the project was given in one region over the period, in
    resource hours, as nova counted it.

    The timestamps go without their timezone: novaclient sends them as
    they are and nova reads them as utc, so an offset on them is at
    best redundant. Nova answers with a page of the instances that ran
    in the period, a thousand of them by default, and the totals are
    of that page; a project of that size would have to ask nova
    directly.
    """
    start, end = period
    logger.debug(f'=> get usage in region {region}')
    return nova_client(region).get_usage(project.id,
                                         start.replace(tzinfo=None),
                                         end.replace(tzinfo=None))

def list_compute_quota(region, project):
    """The nova quota of a project in one region, with its use."""
    logger.debug(f'=> get compute quota in region {region}')
    return nova_client(region).get_quota(project.id, detail=True)

def list_volume_quota(region, project):
    """The cinder quota of a project in one region, with its use."""
    logger.debug(f'=> get volume quota in region {region}')
    return cinder_client(region).get_quota(project.id, usage=True)

def may_use_volume_type(region, project, volume_type):
    """
    Whether a project may use a volume type in one region.

    A public type is open to every project and needs nothing else
    asked. A private one is granted project by project and region by
    region, the way project.py grants it, so it is asked for the same
    way: look for the project on the type's access list.
    """
    logger.debug(f'=> check access to volume type {volume_type} in {region}')
    client = cinder_client(region)
    found = [vtype for vtype in client.get_volume_types()
             if vtype.name == volume_type]
    if not found:
        logger.debug(f'=> no volume type {volume_type} in {region}')
        return False
    # A type cinder reports no visibility for is read as public, which
    # is what a type is until it is made private.
    if found[0].is_public is not False:
        logger.debug(f'=> volume type {volume_type} is public in {region}')
        return True
    access = client.get_volume_type_access(found[0])
    if access is None:
        # The cinder client logs the error it swallowed. Read it as no
        # access rather than report a quota on a type the project may
        # turn out not to be allowed to use.
        return False
    return any(granted.project_id == project.id for granted in access)

#---------------------------------------------------------------------
# Data collection
#---------------------------------------------------------------------
def collect_project(project, groups, verbose, quotas, period=None):
    """
    Collect everything the report shows for one project, as plain
    dicts and lists. Nothing here prints, so the same structure feeds
    the rich output, --format json, the pdf and the mail attachment.

    What to collect is passed in rather than read from the options,
    since the attachment the enddate and quarantine actions send is a
    report of its own and not the one the command line asked for.
    """
    report = {'metadata': collect_metadata(project),
              'users': collect_users(project)}
    if quotas:
        report['quotas'] = collect_quotas(project)
    # Read by what the project holds and by the disks of its
    # instances, so fetched here where both can be given the same
    # listing, and only where one of them is being reported.
    volumes = (project_volumes(project)
               if verbose or 'disk' in groups else [])
    if verbose:
        report['zones'] = collect_zones(project)
        report['volumes'] = collect_volumes(volumes)
        report['snapshots'] = collect_snapshots(project)
        report['images'] = collect_images(project)
        report['instances'] = collect_instances(project)
        report['dormant'] = dormant_tally(
            [row['status'] for row in report['instances']],
            [row['status'] for row in report['volumes']])
    else:
        report['counts'], report['dormant'] = collect_counts(project)
    if groups:
        report['telemetry'] = collect_telemetry(project, period, groups,
                                                volumes)
    return report

def collect_metadata(project):
    """
    The project properties worth reporting. Most of them are optional
    keystone properties rather than real attributes, hence the getattr
    defaults.
    """
    return {'name': project.name,
            'id': project.id,
            'enabled': bool(project.enabled),
            'admin': getattr(project, 'admin', '(unknown)'),
            'contact': getattr(project, 'contact', '(none)'),
            'type': getattr(project, 'type', '(unknown)'),
            'org': getattr(project, 'org', '(none)'),
            'created': short_date(getattr(project, 'createdate', '(unknown)')),
            'enddate': getattr(project, 'enddate', '(none)'),
            'description': project.description or '(none)',
            'accesses': collect_accesses(project)}

def collect_accesses(project):
    """
    The access tags of a project, with the '_access' suffix stripped.
    A project tagged 'uio_access' grants access to uio resources.
    """
    accesses = []
    for tag in kc.list_project_tags(project.id):
        match = re.match(r'^(.+)_access$', tag)
        if match:
            accesses.append(match.group(1))
    return sorted(accesses)

def collect_users(project):
    """
    The users holding a role in the project, grouped by role name. The
    role assignments are on groups, one group per user, so the group
    name is the user. A disabled user has a group suffixed
    '-disabled', which is kept but marked.
    """
    users = {role: [] for role, _label in ROLE_LABELS}
    for assignment in kc.list_roles(project_name=project.name):
        role = assignment['role']
        if role not in users:
            logger.debug(f"=> unknown role {role} in project {project.name}")
            users[role] = []
        name = assignment['group'].replace('-group', '')
        users[role].append(name.replace('-disabled', ' (disabled)'))
    return {role: sorted(names) for role, names in users.items() if names}

# The kinds of per region resource the counts report, as
# key -> listing function. Used to issue one job per kind and region,
# and to put the answers back where they belong.
COUNTED = (('volumes', list_volumes),
           ('snapshots', list_snapshots),
           ('images', list_images),
           ('instances', list_instances))

def collect_counts(project):
    """
    Count the resources of the project without listing them. Zones are
    global, the rest are counted per region, so that the report shows
    where the resources are.

    The listings do not depend on each other, so all of them are asked
    for at once: one job per kind and region, plus one for the zones.
    """
    used = sorted(regions)
    designate_client()
    prewarm(used, cinder_client, glance_client, nova_client)
    jobs = [partial(list_zones, project)]
    jobs += [partial(lister, region, project)
             for region in used for _key, lister in COUNTED]
    results = iter(in_parallel(jobs))
    counts = {'zones': len(next(results))}
    states = {key: [] for key, _lister in COUNTED}
    for key, _lister in COUNTED:
        counts[key] = {}
    for region in used:
        for key, _lister in COUNTED:
            found = next(results)
            counts[key][region] = len(found)
            states[key] += [getattr(item, 'status', '') for item in found]
    return counts, dormant_tally(states['instances'], states['volumes'])

def dormant_tally(instance_states, volume_states):
    """
    How much of what the project holds is doing nothing: instances
    that are not running and volumes attached to nothing, each counted
    against the whole of its kind.

    Taken from the states alone, so that the counting pass and the
    full listings answer from the same rule.
    """
    return {kind: {'dormant': sum(1 for state in states
                                  if state in DORMANT_STATES[kind]),
                   'total': len(states)}
            for kind, states in (('instances', instance_states),
                                 ('volumes', volume_states))}

def dormant_notes(dormant):
    """
    What the project is holding quota for without using it, in words.
    A kind it has none of is passed over in silence rather than
    reported as none.
    """
    notes = []
    for key, state, held in DORMANT_NOTES:
        found = dormant.get(key) or {}
        idle, total = found.get('dormant', 0), found.get('total', 0)
        if not idle:
            continue
        noun = key if total != 1 else key[:-1]
        notes.append(f'{idle} of {total} {noun} '
                     f"{'is' if idle == 1 else 'are'} {state}, and "
                     f"{'holds' if idle == 1 else 'hold'} {held} "
                     'all the same')
    return notes

# The quota listings one region needs. Nova and cinder answer
# independently, so each is a job of its own.
QUOTA_LISTED = (list_compute_quota, list_volume_quota)

def collect_quotas(project):
    """
    The quotas of the project and how much of each is in use, per
    region. Quotas are granted per region, so a project can sit at its
    limit in one region and be empty in another.

    Each region needs its two quota answers and, for a quota that
    belongs to a private volume type, whether the project may use that
    type there. All of it is asked for at once.
    """
    used = sorted(regions)
    prewarm(used, nova_client, cinder_client)
    gated = sorted(QUOTA_VOLUME_TYPE.items())
    jobs = []
    for region in used:
        jobs += [partial(lister, region, project) for lister in QUOTA_LISTED]
        jobs += [partial(may_use_volume_type, region, project, volume_type)
                 for _key, volume_type in gated]
    results = iter(in_parallel(jobs))
    quotas = {}
    for region in used:
        reported = {}
        for _lister in QUOTA_LISTED:
            reported.update(next(results) or {})
        allowed = set()
        for key, _volume_type in gated:
            if next(results):
                allowed.add(key)
        quotas[region] = quota_amounts(reported, allowed)
    return quotas

def quota_amounts(reported, allowed):
    """
    Pick the quotas the report shows out of everything nova and cinder
    answered with, as {key: {'used': n, 'limit': n}}. 'allowed' holds
    the gated quotas the project may use in this region.

    'reserved' is left out of the amount in use: it counts resources
    part way through being created, which is a moment rather than
    something to report. A limit below zero means unlimited and is kept
    as it came, so that the output can say so rather than draw it.

    A quota the api does not report is left out rather than shown as
    zero, as is a quota on a volume type the project may not use.
    """
    amounts = {}
    for key, _label, _divisor in QUOTA_FIELDS:
        quota = reported.get(key)
        if not isinstance(quota, dict):
            logger.debug(f'=> no quota reported for {key}')
            continue
        if key in QUOTA_VOLUME_TYPE and key not in allowed:
            logger.debug(f'=> no access to the volume type of {key}')
            continue
        amounts[key] = {'used': quota.get('in_use', 0),
                        'limit': quota.get('limit', 0)}
    return amounts

def collect_zones(project):
    """The dns zones of the project. Designate is not region aware."""
    return [{'id': zone['id'], 'name': zone['name']}
            for zone in list_zones(project)]

def project_volumes(project):
    """
    The volumes of the project in every selected region, in detail, as
    (region, volume).

    Fetched once and handed to both the parts of the report that read
    them - the listing of what the project holds, and the disks of its
    instances - rather than cached: a keystone project defines
    equality and no hash, so it cannot be the key of anything.

    The detailed listing is the one that has to be asked for. The
    short one carries the id of a volume and little else, its
    attachments included.
    """
    return [(region, volume)
            for region, found in per_region(cinder_client, list_volumes,
                                            project, True)
            for volume in found]

def collect_volumes(volumes):
    """The volumes of the project, in every selected region."""
    return [{'id': volume.id,
             'size': f'{volume.size} GiB',
             'type': volume.volume_type,
             'status': volume.status,
             'region': region}
            for region, volume in volumes]

def collect_snapshots(project):
    """The volume snapshots of the project, in every selected region."""
    snapshots = []
    for region, found in per_region(cinder_client, list_snapshots,
                                    project, True):
        for snapshot in found:
            snapshots.append({'id': snapshot.id,
                              'name': snapshot.name or '(none)',
                              'size': f'{snapshot.size} GiB',
                              'status': snapshot.status,
                              'volume': snapshot.volume_id,
                              'region': region})
    return snapshots

def collect_images(project):
    """
    The private images owned by the project. Public and shared images
    are left out, since they are not the project's own resources.
    """
    images = []
    for region, found in per_region(glance_client, list_images, project):
        for image in found:
            size = image.size if isinstance(image.size, int) else None
            images.append({'id': image.id,
                           'name': image.name,
                           'created': short_date(image.created_at),
                           'size': f'{int(size / 1024)} KiB' if size else 'n/a',
                           'type': getattr(image, 'image_type', 'n/a'),
                           'owner': getattr(image, 'owner_user_name', 'n/a'),
                           'status': image.status,
                           'region': region})
    return images

def collect_instances(project):
    """The instances of the project, in every selected region."""
    instances = []
    for region, found in per_region(nova_client, list_instances, project):
        for instance in found:
            ipv4, ipv6 = instance_addresses(instance)
            user = get_object('user', instance.user_id)
            image_name, image_status = image_of(region, image_id_of(instance))
            instances.append({'id': instance.id,
                              'name': instance.name,
                              'status': instance.status,
                              'owner': user.name if user else '(deleted user)',
                              'ipv4': ', '.join(ipv4) if ipv4 else '(none)',
                              'ipv6': ', '.join(ipv6) if ipv6 else '(none)',
                              'region': region,
                              'flavor': instance.flavor.get('original_name',
                                                            'unknown'),
                              'image': f'{image_name} [{image_status}]'})
    return instances

def telemetry_period():
    """
    Resolve the options that set the period to report into a pair of
    timezone aware UTC datetimes.

    --month and --year name a period by the calendar; --start and
    --end give one outright. With none of them the period is the last
    TELEMETRY_DAYS days; with only --start it runs until now; with
    only --end it runs for TELEMETRY_DAYS up to that end.
    """
    now = datetime.now(timezone.utc)
    if options.month is not None or options.year is not None:
        return calendar_period(now)
    start = parse_timestamp(options.start, '--start')
    end = parse_timestamp(options.end, '--end')
    if not start and not end:
        start, end = now - timedelta(days=TELEMETRY_DAYS), now
    elif not end:
        end = now
    elif not start:
        start = end - timedelta(days=TELEMETRY_DAYS)
    if start >= end:
        himutils.fatal(f'the telemetry period starts at {fmt_time(start)} '
                       f'and ends at {fmt_time(end)}, which is not a period')
    return start, end

def calendar_period(now):
    """
    The period --month and --year name.

    --year on its own is a whole year and --month on its own a month,
    and the two together a month of that year. A period that has not
    ended yet is cut off at now rather than run to a date that has not
    come, so that a chart of this month is not seven eighths empty.
    """
    year = calendar_year(now)
    if options.month is None:
        start = datetime(year, 1, 1, tzinfo=timezone.utc)
        end = datetime(year + 1, 1, 1, tzinfo=timezone.utc)
    else:
        year, month = calendar_month(now, year)
        start = datetime(year, month, 1, tzinfo=timezone.utc)
        end = (datetime(year + 1, 1, 1, tzinfo=timezone.utc) if month == 12
               else datetime(year, month + 1, 1, tzinfo=timezone.utc))
    if start > now:
        himutils.fatal(f'{fmt_time(start)} is in the future, and there is '
                       'nothing to report for a period that has not begun')
    return start, min(end, now)

def calendar_year(now):
    """The year --year names, which is this one unless it says."""
    value = options.year
    if value is None or value == 'current':
        return now.year
    value = value.strip()
    if not re.fullmatch(r'\d{4}', value):
        himutils.fatal(f'--year {value} is not a year, use four digits '
                       f'such as {now.year}')
    return int(value)

def calendar_month(now, year):
    """
    The (year, month) --month names.

    Given no name it is the month before this one, which in january is
    december of the year before: given on its own, --month means the
    month before this one and not a month of this year. That leaves it
    saying nothing at all about which month of another year is meant,
    so with --year it has to be named.
    """
    value = options.month
    if value == 'previous':
        if year != now.year:
            himutils.fatal('--month needs the name of a month when --year '
                           'names a year other than this one')
        before = datetime(now.year, now.month, 1,
                          tzinfo=timezone.utc) - timedelta(days=1)
        return before.year, before.month
    name = value.strip().lower()
    found = [number for number, month in enumerate(MONTH_NAMES, start=1)
             if len(name) >= MONTH_SHORTEST and month.startswith(name)]
    if not found:
        himutils.fatal(f'--month {value} is not a month, use '
                       f'{MONTH_NAMES[0]} through {MONTH_NAMES[-1]}, or '
                       f'the first {MONTH_SHORTEST} letters of one')
    return year, found[0]

def telemetry_groups():
    """
    Which chart groups --telemetry asks for. Given no list, or 'all',
    it is every group. The groups come back in the order they are
    drawn, so that '-t network cpu' still reports cpu first.

    The option holds one list per occurrence, so '-t' on its own is a
    list of nothing: that is the no list case, and every other way of
    naming no group at all is a typo the run stops on.
    """
    if options.telemetry is None or not any(options.telemetry):
        return list(TELEMETRY_GROUPS)
    chosen = set()
    for item in split_values(options.telemetry, '--telemetry'):
        item = item.lower()
        if item == 'all':
            return list(TELEMETRY_GROUPS)
        if item not in TELEMETRY_GROUPS:
            himutils.fatal(f'unknown telemetry group {item}, use '
                           f"{', '.join(TELEMETRY_GROUPS)} or all")
        chosen.add(item)
    return [name for name in TELEMETRY_GROUPS if name in chosen]

def collect_telemetry(project, period, groups, volumes=()):
    """
    Collect the use of the project over the period, summed over the
    instances it is running, for each group of charts asked for.

    Only the groups asked for are collected, so '-t cpu' makes no call
    about disks or interfaces at all.
    """
    start, end = period
    instances = [(region, instance)
                 for region, found in per_region(nova_client, list_instances,
                                                 project)
                 for instance in found]
    telemetry = {
        'start': fmt_time(start),
        'end': fmt_time(end),
        # The same period in words, for a headline to carry. Phrased
        # here, where both ends are still datetimes, rather than read
        # back out of the two strings above.
        'period': period_phrase(start, end),
        'groups': groups,
        # The regions the charts below are missing, filled in once the
        # series have been asked for. Named here so that every report
        # has the key, whether or not anything was asked of gnocchi.
        'unreachable': {},
        'instances': len(instances),
        'allocated_vcpus': sum(int(instance.flavor.get('vcpus') or 0)
                               for _region, instance in instances),
        'allocated_memory_mib': sum(int(instance.flavor.get('ram') or 0)
                                    for _region, instance in instances),
        # By name, so that the table reads in an order the reader
        # chose; by region after it, since one name can be used in
        # more than one region.
        'per_instance': [{'id': instance.id,
                          'name': instance.name,
                          'region': region,
                          'vcpus': int(instance.flavor.get('vcpus') or 0),
                          'memory_mib': int(instance.flavor.get('ram') or 0),
                          'root_device': root_device(instance),
                          # Filled in by collect_disks() where the
                          # disks were collected and there is more
                          # than one of them.
                          'disks': []}
                         for region, instance in sorted(
                             instances, key=lambda found: (found[1].name,
                                                           found[0]))]}
    # Before the early return: a project that runs nothing now may
    # still have run something during the period, and that is the one
    # thing only nova can tell the report.
    telemetry['usage'] = collect_usage(project, period)
    if not instances:
        return telemetry
    keys = [key for group in groups for key in GROUP_SERIES[group]]
    fetched, unreachable = fetch_all_series(project, instances, period, keys)
    telemetry['unreachable'] = unreachable
    for key in keys:
        telemetry[key] = collect_series(key, fetched[key])
    if 'disk' in groups:
        collect_disks(telemetry, volumes)
    return telemetry

def root_device(instance):
    """
    Which disk of an instance holds its operating system, as the bare
    device name gnocchi keeps it under, or None where nova does not
    say.

    Nova reports it as a path, '/dev/sda'. It is an extended attribute
    and not every instance carries it, so the absence is a case of its
    own rather than something to be worked around here: collect_disks()
    falls back to the one disk an instance has, and an instance with
    several and no root named has all of them reported under it.
    """
    found = getattr(instance, 'OS-EXT-SRV-ATTR:root_device_name', None)
    if not found:
        return None
    return str(found).removeprefix(DEVICE_PREFIX) or None

def collect_disks(telemetry, volumes):
    """
    Name the disks each instance has besides the one it boots from, so
    that the table can report them one to a line under it.

    The devices are the ones that reported measures, not the ones the
    project holds: a volume attached after the period, or one that
    never reported, has nothing to put on a line. Each is named after
    the volume cinder says is attached there now, and a disk with
    nothing attached at it says so instead.
    """
    attached, deviceless = collect_attachments(volumes)
    for row in telemetry['per_instance']:
        devices = sorted({device for key in SPLIT_SERIES
                          for device in (((telemetry.get(key) or {})
                                          .get('devices') or {})
                                         .get(row['id']) or {})})
        # One disk is the root disk, whatever nova did or did not say
        # about it, and belongs on the instance's own line.
        if not row['root_device'] and len(devices) == 1:
            row['root_device'] = devices[0]
        # Where the instance has an attachment cinder records no
        # device for, an unnamed disk may be that volume rather than a
        # detached one, and there is no telling which: the device is
        # left to stand on its own. The same where nova named no root
        # disk, since one of the devices listed is that disk, which
        # never had a volume to name.
        certain = (bool(row['root_device'])
                   and (row['region'], row['id']) not in deviceless)
        row['disks'] = [
            {'device': device,
             'label': disk_label(device,
                                 attached.get((row['region'], row['id'],
                                               device)),
                                 certain)}
            for device in devices if device != row['root_device']]
        for disk in row['disks']:
            if disk['label'] == disk['device']:
                logger.debug('=> no volume attached at %s of %s, and no '
                             'saying whether it was detached',
                             disk['device'], row['name'])

def collect_attachments(volumes):
    """
    Where the volumes of the project are attached, out of the listing
    collect_project() made, as ({(region, instance id, device):
    volume}, {(region, instance id) with an attachment that names no
    device}).

    A volume attached to nothing, or attached to something in another
    project, has no line of its own to name and is left out.

    The second of the two is what keeps the report from calling a disk
    detached when it is not. Cinder records the device of an
    attachment made the old way, through the server; an attachment
    made through the attachment api, as a csi driver makes them, can
    carry none. Such a volume is attached to the instance and cannot
    be placed at one of its devices, so every unnamed disk of that
    instance is left unexplained rather than explained wrongly.
    """
    attached = {}
    deviceless = set()
    for region, volume in volumes:
        for attachment in (getattr(volume, 'attachments', None) or []):
            device = (attachment.get('device') or '')
            server = attachment.get('server_id')
            if not server:
                continue
            if not device:
                deviceless.add((region, server))
                continue
            attached[(region, server,
                      device.removeprefix(DEVICE_PREFIX))] = volume
    return attached, deviceless

def disk_label(device, volume, certain=False):
    """
    How one disk is named where it stands under its instance: the
    device, and the volume attached there where there is one.

    A volume is named by its name where it has one and by the start of
    its id where it does not, which is enough to find it by in the
    listing of volumes that carries the whole id. The size comes along
    either way: it is what tells two volumes of a project apart at a
    glance.

    A disk with nothing attached at it is said to be detached, but only
    where that is the one thing it can be - 'certain' - and otherwise
    left as the bare device: the report says what it knows and no
    more.
    """
    if volume is None:
        if not certain:
            return device
        return f'{device} {CLAUSE_DOT} {DISK_UNATTACHED}'
    name = (getattr(volume, 'name', '') or '').strip()
    return f' {CLAUSE_DOT} '.join([device, name or short_id(volume.id),
                                   f'{volume.size} GiB'])

def short_id(value):
    """
    Enough of an id to find the whole of it by, where the whole of it
    is printed elsewhere in the same report. An id already that short
    is printed whole and without an ellipsis, since a cut is only
    worth marking where something was cut.
    """
    return (str(value) if len(str(value)) <= ID_SHORT
            else f'{str(value)[:ID_SHORT]}\u2026')

def telemetry_warnings(telemetry):
    """
    What the charts are missing, as a sentence per region.

    A region that could not be asked is not a region with nothing to
    report: the charts are drawn from whatever did answer, and the
    counts under them are of the instances that did, so the report
    says which region is missing rather than let a part of the use be
    read as the whole of it.
    """
    return [f'telemetry could not be collected in {region}: {reason}'
            for region, reason in sorted((telemetry.get('unreachable')
                                          or {}).items())]

def collect_usage(project, period):
    """
    The resource hours the project was given over the period, per
    region, and the instances they were spread over.

    Counted by nova rather than measured by gnocchi: an hour is an
    hour the project held the vcpus and the memory, used or idle, and
    it counts instances that have since been deleted, which nothing
    else in the report can see.
    """
    return {region: usage_amounts(found)
            for region, found in per_region(nova_client, list_usage,
                                            project, period)}

def usage_amounts(usage):
    """
    One region's usage, in the units the report names. Nova counts
    memory in MiB, and reports an instance that was deleted during the
    period with the hour it ended at.
    """
    servers = getattr(usage, 'server_usages', None) or []
    return {'hours': getattr(usage, 'total_hours', 0.0) or 0.0,
            'vcpu_hours': getattr(usage, 'total_vcpus_usage', 0.0) or 0.0,
            'memory_gib_hours': (getattr(usage, 'total_memory_mb_usage', 0.0)
                                 or 0.0) / 1024,
            'disk_gib_hours': (getattr(usage, 'total_local_gb_usage', 0.0)
                               or 0.0),
            'instances': len(servers),
            'deleted': sum(1 for server in servers
                           if server.get('ended_at'))}

def usage_grid(usage):
    """
    The resource hours as a grid: a measure to a row, a region to a
    column, with a total where there is more than one region.

    Shared by the terminal and the pdf, so that neither can come to
    add them up differently. Nothing at all where no instance of the
    project ran in the period: a table of zeros says less than the
    line of text that replaces it.
    """
    used = sorted(usage)
    if not used or not any(found['hours'] for found in usage.values()):
        return None
    rows = []
    for key, label in USAGE_ROWS:
        values = [usage[region][key] for region in used]
        rows.append({'label': label,
                     'cells': [f'{value:,.0f}' for value in values],
                     'total': f'{sum(values):,.0f}'})
    return {'regions': used, 'rows': rows, 'totals': len(used) > 1,
            'note': usage_note(usage)}

def usage_note(usage):
    """
    How many instances the hours were spread over, and how many of
    them are gone: an instance deleted during the period is counted
    here and nowhere else in the report.
    """
    ran = sum(found['instances'] for found in usage.values())
    deleted = sum(found['deleted'] for found in usage.values())
    if not ran:
        return ''
    note = (f"{ran} {'instance' if ran == 1 else 'instances'} "
            f"ran in the period")
    if deleted:
        note += (f", {deleted} of which "
                 f"{'has' if deleted == 1 else 'have'} since been deleted")
    return note

def fetch_all_series(project, instances, period, keys):
    """
    Fetch every series the report needs, as ({series key: [(instance
    id, device, buckets)]}, {region: what went wrong}) with one entry
    per resource that answered and one per region that could not be
    asked.

    One request per metric and region, all of them asked for at once.
    Each request stands on its own - gnocchi is asked about one metric
    in one region - so the whole round costs about as much as its
    slowest request rather than the sum of them. That matters more here
    than anywhere else in the report: the aggregation is done by the
    server, which makes each of these requests a slow one.

    Each answer is bucketed where it is read and the points it was
    read from are let go there, so that what this returns is a
    hundred and twenty numbers per series rather than every measure
    gnocchi keeps of it. What a project holds decides the size of one
    answer; without this it would decide the size of the whole round,
    which is how a project of several hundred disks came to be killed
    for the memory it asked for.

    A project with more instances than one request covers is asked
    about a slice of them at a time, so that what it holds does not
    decide the size of one answer either.
    """
    by_region = sorted(instances_by_region(instances).items())
    prewarm([region for region, _ids in by_region], gnocchi_client)
    jobs, labels = [], []
    for key in keys:
        resource_type, metric, aggregation, _unit, convert = SERIES[key]
        attribute = GROUPBY[resource_type]
        for region, instance_ids in by_region:
            chunks = instance_chunks(instance_ids)
            for chunk in chunks:
                labels.append((key, region))
                jobs.append(partial(fetch_series, region, resource_type,
                                    metric, aggregation, period,
                                    telemetry_search(project.id, attribute,
                                                     chunk, len(chunks) > 1),
                                    chunk, convert))
    fetched = {key: [] for key in keys}
    unreachable = {}
    for (key, region), (found, failure) in zip(labels, in_parallel(jobs)):
        fetched[key] += found
        # Every request to a region that cannot be reached fails the
        # same way, so the first reason stands for all of them.
        if failure:
            unreachable.setdefault(region, failure)
    return fetched, unreachable

def instance_chunks(instance_ids):
    """
    The instances of one region in the slices one request each covers,
    as [[instance id]], which for a project small enough to ask about
    at once is one slice holding all of them.

    Sorted, so that the slices are the same from one run to the next
    and so that the order the series are asked for in - which is the
    order they are summed in, and a sum of floats depends on its
    order - does not turn on the order a set of ids happens to
    iterate in, which python decides anew per process.
    """
    ids = sorted(instance_ids)
    # Rounded up, so that TELEMETRY_CHUNKS slices hold all of them.
    size = max(TELEMETRY_CHUNK, -(-len(ids) // TELEMETRY_CHUNKS))
    return [ids[at:at + size] for at in range(0, len(ids), size)]

def telemetry_search(project_id, attribute, instance_ids, split):
    """
    What one telemetry request searches for: the resources of the
    project, narrowed to the instances this request covers where the
    project was split into more than one request.

    Gnocchi finds the project's resources itself - project_id is a
    built-in attribute of every gnocchi resource - so nothing has to
    be looked up to ask the question. Where the project is split, the
    instances are named by the same attribute the answer is grouped
    by: a disk and an interface carry the instance they belong to, an
    instance is itself.

    A project that fits in one request is searched for by project
    alone, exactly as it was before there was any splitting to do, so
    that the narrowing is only ever in play where there is a reason
    for it.
    """
    search = {'=': {'project_id': project_id}}
    if not split:
        return search
    return {'and': [search, {'in': {attribute: list(instance_ids)}}]}

def gather_fetched(fetched):
    """
    Gather the series that answered three ways: in the order they
    answered, by instance, and by device.

    An instance can have several of a resource - a disk, an interface
    - and what the instance used is all of them together, which is why
    the same bucketed series is gathered under the instance and under
    its device both.
    """
    series, by_instance, by_device = [], {}, {}
    for instance_id, device, bucketed in fetched:
        # A resource gnocchi answered about and had no measure for.
        # It is here to be counted - it answered - and has no series
        # to gather.
        if bucketed is None:
            continue
        series.append(bucketed)
        by_instance.setdefault(instance_id, []).append(bucketed)
        if device:
            (by_device.setdefault(instance_id, {})
             .setdefault(device, []).append(bucketed))
    return series, by_instance, by_device

def collect_series(key, fetched):
    """
    Collect one series: the project's total of one metric over the
    period, summed over whichever of its resources reported it.

    The series of each resource are summed here rather than by gnocchi,
    over the grid of TELEMETRY_BUCKETS buckets each was put onto as it
    was read, so that the sum is of comparable numbers rather than of
    whatever timestamps each resource reported at, and so that the
    report can say how many instances had measures.

    Summed twice over, where a resource is a device: once per instance
    for the instance's own figures, and once per device for the lines
    the table sets under it. The two are taken from the same buckets,
    so a disk cannot come to disagree with the instance it is in.
    """
    _resource_type, metric, aggregation, unit, _convert = SERIES[key]
    series, by_instance, by_device = gather_fetched(fetched)
    # 'collected' counts the resources gnocchi answered for, which for
    # a disk or an interface is more than one per instance;
    # 'reporting' counts instances either way, so the charts read
    # alike. A resource gnocchi left out entirely counts as neither,
    # which is why one is taken before the measures are looked at and
    # the other after.
    return {'metric': (f'{metric} {aggregation}' if aggregation != 'mean'
                       else metric),
            'unit': unit,
            'collected': len(fetched),
            'reporting': len(by_instance),
            # Summed over every resource that answered, in the order
            # they answered in, and not out of the per instance sums:
            # the total is what the charts are drawn from and must not
            # shift by a rounding step for being added up differently.
            'values': sum_series(series),
            'instances': {instance_id: series_figures(sum_series(found))
                          for instance_id, found in by_instance.items()},
            # Empty for a series that is not per device, where every
            # figure is the instance's own.
            'devices': {instance_id: {device: series_figures(
                                          sum_series(found))
                                      for device, found in devices.items()}
                        for instance_id, devices in by_device.items()}}

def series_figures(values):
    """
    The average and the peak of one series, over the buckets that have
    a measure in them. A bucket with no measure is left out rather
    than counted as a zero, the way the chart summaries read it.
    """
    found = [value for value in values if value is not None]
    if not found:
        return None
    return {'average': sum(found) / len(found), 'peak': max(found)}

def instances_by_region(instances):
    """The ids of the project's instances, grouped by region."""
    wanted = {}
    for region, instance in instances:
        wanted.setdefault(region, set()).add(instance.id)
    return wanted

def fetch_series(region, resource_type, metric, aggregation, period,
                 search, instance_ids, convert):
    """
    Fetch one metric for every resource of one type that belongs to the
    project, as ([(instance id, device, buckets)], what went wrong)
    with one entry per resource and nothing the second way round when
    the region answered - with measures or with none of them. The
    device is None for a resource that is an instance.

    This is one request per metric and region, or per slice of the
    instances where the project was too large to ask about at once -
    telemetry_search() has settled which, and what the request asks
    for. The answer is grouped by the attribute naming the instance
    each resource belongs to, and by the one naming the device where
    the resource is one, so nothing has to be looked up or fetched
    per instance, disk or interface. Grouping by both costs no more
    than grouping by the instance alone: it is the same request, and
    the same resources are read for it.

    No aggregation across metrics is asked for: the series come back
    one per resource and are summed in collect_series(). That keeps the
    per instance counts, keeps the clamping of a negative rate local,
    and means needed_overlap and fill never come into it - gnocchi is
    not being asked to decide what an absent instance contributes.

    The answer is filtered to the instances the request covers, so a
    resource left behind by a deleted one is not counted - which the
    search has already seen to where the project was split, and which
    is left in either way: it is the one thing here that does not cost
    a request.

    Each series is bucketed here, as the answer is read, and the
    answer is taken apart while it is read so that the measures of a
    series are freed once its buckets exist. Gnocchi answers about
    every resource of the project at every granularity its policy
    keeps - measured at 286 bytes a point, which for a project of 450
    disks over 30 days is 620 MiB of one answer - and of all that the
    report keeps a hundred and twenty numbers per series.
    """
    start, end = period
    client = gnocchi_client(region).get_client()
    attribute = GROUPBY[resource_type]
    device_attribute = DEVICE_ATTRIBUTE.get(resource_type)
    try:
        groups = client.aggregates.fetch(
            operations=f'(metric {metric} {aggregation})',
            search=search,
            resource_type=resource_type,
            groupby=([attribute] if not device_attribute
                     else [attribute, device_attribute]),
            start=start,
            stop=end)
    except TELEMETRY_ANSWERED as exc:
        logger.debug(f'=> no {metric} {aggregation} for {resource_type} '
                     f'in {region}: {exc}')
        return [], None
    except gnocchi_exceptions.ClientException as exc:
        reason = failure_reason(exc)
        # Logged as a warning, not debug: this one reaches logs/ on an
        # ordinary run, which is where a cron job is read from. The
        # whole of what came back follows it at debug level: a report
        # wants the short of it, and someone looking into why wants
        # all of it.
        logger.warning('=> could not get %s %s for %s in %s: %s',
                       metric, aggregation, resource_type, region, reason)
        logger.debug('=> %s %s for %s in %s failed with: %s',
                     metric, aggregation, resource_type, region, exc)
        return [], reason
    found = []
    # Read from the front and dropped as it goes, which is what frees
    # a group's measures before the next group is read. Reversed
    # first so that the order the series are summed in is the order
    # gnocchi answered in: a sum of floats depends on its order, and
    # the charts are drawn from that sum.
    groups.reverse()
    while groups:
        group = groups.pop()
        grouped = group.get('group') or {}
        instance_id = grouped.get(attribute)
        if instance_id not in instance_ids:
            logger.debug(f'=> skip {resource_type} of {instance_id}, '
                         'not an instance of this project')
            continue
        device = grouped.get(device_attribute) if device_attribute else None
        for rows in leaf_series((group.get('measures') or {}).get('measures')):
            interval, points = pick_granularity(rows)
            if not points:
                found.append((instance_id, device, None))
                continue
            found.append((instance_id, device, bucket_series(
                [(timestamp, convert(value, interval))
                 for timestamp, value in points], period)))
    logger.debug(f'=> {len(found)} {metric} series in {region}')
    return found, None

def failure_reason(exc):
    """
    What one region's failure says in a report, out of the exception
    the client raised.

    Gnocchi answers for itself in words, and those go in as they are.
    A gateway answering in its place answers for nobody: there is
    nothing in its page a reader of a report wants, and the status
    line says the whole of what is known - HTTP 504 Gateway Timeout.

    A failure with no status at all is one that never reached a
    server: a connection refused, a read that timed out on this side.
    What the client says about those is already a sentence.
    """
    code = getattr(exc, 'code', None)
    message = ' '.join(str(getattr(exc, 'message', '') or '').split())
    if not code or (message and not FAILURE_MARKUP.search(message)):
        return str(exc)
    try:
        phrase = HTTPStatus(int(code)).phrase
    except ValueError:
        phrase = ''
    return ' '.join(part for part in (f'HTTP {code}', phrase) if part)

def leaf_series(measures):
    """
    Yield every time series in an aggregates answer. Gnocchi nests them
    by resource id, then metric name, then aggregation, and a group
    holds one per resource, so an instance with two disks yields two.
    """
    if isinstance(measures, list):
        yield measures
    elif isinstance(measures, dict):
        for value in measures.values():
            yield from leaf_series(value)

def pick_granularity(rows):
    """
    Choose which granularity's points to use out of a series, as
    (interval, [(timestamp, value)]).

    Gnocchi answers with every granularity its archive policy keeps,
    mixed together - 10 minutes, an hour and a day for nrec-telemetry -
    so one of them is picked for the points: the coarsest that still
    holds a point per chart bucket. That keeps the work down without
    losing any resolution the report would have shown.

    'interval' is the finest granularity the policy keeps, which is
    what a rate has to be divided by, and not the granularity the
    points were read at. Gnocchi builds 'rate:mean' by differencing the
    samples as they arrive and then averaging those differences into
    each bucket, so a rate is the mean change per collection interval
    however coarsely it is read: the same number at ten minutes and at
    an hour, not six times larger. Measured on a real instance, six
    consecutive 600s points of 3.87e9 come back as a single 3600s point
    of 3.873e9 - their mean, not their sum.
    """
    by_granularity = {}
    for timestamp, granularity, value in rows:
        by_granularity.setdefault(granularity, []).append((timestamp, value))
    if not by_granularity:
        return None, []
    finest = min(by_granularity)
    for granularity in sorted(by_granularity, reverse=True):
        if len(by_granularity[granularity]) >= TELEMETRY_BUCKETS:
            return finest, by_granularity[granularity]
    return finest, by_granularity[finest]

def bucket_series(points, period):
    """
    Average one instance's series into TELEMETRY_BUCKETS equal buckets
    spanning the period. A bucket with no measure in it is None rather
    than zero, so that a gap in the data is not reported as idle.
    """
    start, end = period
    span = (end - start).total_seconds()
    totals = [0.0] * TELEMETRY_BUCKETS
    counts = [0] * TELEMETRY_BUCKETS
    for timestamp, value in points:
        offset = (timestamp - start).total_seconds()
        if offset < 0 or offset >= span:
            continue
        index = int(offset / span * TELEMETRY_BUCKETS)
        totals[index] += value
        counts[index] += 1
    return [total / count if count else None
            for total, count in zip(totals, counts)]

def sum_series(series):
    """
    Sum the per instance series into one project series. A bucket is
    None only where no instance reported at all, so an instance that
    was not running for part of the period does not blank out the
    project total for that part.
    """
    if not series:
        return []
    totals = []
    for index in range(TELEMETRY_BUCKETS):
        values = [instance[index] for instance in series
                  if instance[index] is not None]
        totals.append(sum(values) if values else None)
    return totals

#---------------------------------------------------------------------
# Output functions
#---------------------------------------------------------------------
def output_project(report):
    """Print one project report: a header, its metadata, its resources."""
    output_header(report['metadata'])
    output_metadata(report)
    if 'quotas' in report:
        output_quotas(report['quotas'])
    for key, title, columns in (('zones', 'Zones', ZONE_COLUMNS),
                                ('volumes', 'Volumes', VOLUME_COLUMNS),
                                ('snapshots', 'Snapshots', SNAPSHOT_COLUMNS),
                                ('images', 'Images', IMAGE_COLUMNS),
                                ('instances', 'Instances', INSTANCE_COLUMNS)):
        if key in report:
            output_resources(key, title, columns, report[key])
    if 'telemetry' in report:
        output_telemetry(report['telemetry'])
    console.print()

def output_header(metadata):
    """
    Print the project name as a rule across the terminal. A disabled
    project is called out, since every other line of the report looks
    the same whether the project is usable or not, and so is what the
    user a listing was asked about is to this project.
    """
    name = Text(metadata['name'], style='bold white')
    if metadata.get('membership'):
        name.append(f"  ({metadata['membership']})", style='dim')
    if not metadata['enabled']:
        name.append('  DISABLED', style='bold red')
    console.print()
    console.print(Rule(name, style='blue', align='left'), width=HEADER_WIDTH)

def output_metadata(report):
    """
    Print the project metadata, the users, and - unless the resources
    are listed in full below - the resource counts, as one block of
    aligned label/value lines.
    """
    table = Table(box=None, show_header=False, pad_edge=False)
    table.add_column(justify='right', style='blue', no_wrap=True)
    table.add_column(justify='left', overflow='fold')

    metadata = report['metadata']
    for label, key in (('ID:', 'id'),
                       ('Admin:', 'admin'),
                       ('Contact:', 'contact'),
                       ('Type:', 'type'),
                       ('Organization:', 'org'),
                       ('Created:', 'created'),
                       ('Enddate:', 'enddate'),
                       ('Description:', 'description')):
        table.add_row(label, Text(str(metadata[key])))
    accesses = metadata['accesses']
    table.add_row('Accesses:',
                  Text(' '.join(accesses) if accesses else '(none)'))

    known_roles = [role for role, _label in ROLE_LABELS]
    labels = dict(ROLE_LABELS)
    # Known roles first, in ROLE_LABELS order, then any role keystone
    # has that this script does not know about, so that a new role is
    # reported rather than quietly dropped.
    for role in known_roles + [role for role in report['users']
                               if role not in known_roles]:
        if role in report['users']:
            label = labels.get(role, role.capitalize())
            table.add_row(Text(f'{label}:', style='bold red'),
                          Text('\n'.join(report['users'][role])))

    for key in ('zones', 'volumes', 'snapshots', 'images', 'instances'):
        if key not in report.get('counts', {}):
            continue
        table.add_row(Text(f'{key.capitalize()}:', style='yellow'),
                      Text(format_count(report['counts'][key])))

    console.print(table)
    for note in dormant_notes(report.get('dormant') or {}):
        console.print(Text(f'  {note}', style=TONE_STYLES['warn']))

def output_quotas(quotas):
    """
    Print the quotas as one table per region: the amount in use out of
    the limit, and a bar for the proportion the pdf draws as a pie.
    """
    for region in sorted(quotas):
        rows = [(label, quotas[region][key], divisor)
                for key, label, divisor in QUOTA_FIELDS
                if key in quotas[region]]
        if not rows:
            continue
        table = Table(box=box.SIMPLE_HEAD,
                      title=f'Quotas ({region})',
                      title_justify='left',
                      title_style='bold',
                      header_style='bold magenta',
                      pad_edge=False,
                      show_edge=False)
        table.add_column('QUOTA', justify='left')
        table.add_column('USED', justify='left')
        table.add_column('USE', justify='left')
        for label, quota, divisor in rows:
            table.add_row(Text(label),
                          Text(format_quota(quota, divisor)),
                          quota_bar(quota_fraction(quota)))
        console.print()
        console.print(table)

def quota_bar(fraction):
    """
    A quota as a bar of block glyphs with the percentage beside it,
    and a word for a quota that is running out.

    An unlimited quota gets no bar: there is nothing for the use to be
    a proportion of, and the column beside it already says so.
    """
    if fraction is None:
        return Text('')
    filled = min(round(fraction * QUOTA_BAR_WIDTH), QUOTA_BAR_WIDTH)
    drawn = Text(QUOTA_BAR_USED * filled, style='blue')
    drawn.append(QUOTA_BAR_FREE * (QUOTA_BAR_WIDTH - filled), style='dim')
    drawn.append(f'  {fraction * 100:.0f}%')
    warning, tone = quota_warning(fraction)
    if warning:
        drawn.append(f'  {warning}', style=TONE_STYLES[tone])
    return drawn

def quota_warning(fraction):
    """
    What to say about a quota that is running out, and how to say it.

    A bar that is full and a bar that is overfull are drawn alike,
    since neither can be drawn past the end, so the difference is put
    in words. Over the limit is what a project looks like once its
    quota has been lowered under what it already holds.
    """
    if fraction is None:
        return '', ''
    if fraction > 1:
        return 'over limit', 'alarm'
    if fraction >= 1:
        return 'at limit', 'alarm'
    if fraction >= QUOTA_NEARLY_FULL:
        return 'nearly full', 'warn'
    return '', ''

def output_resources(kind, title, columns, rows):
    """
    Print one resource type as a table. An empty resource list prints
    nothing at all, the way report.py does, so that a project with no
    images is not padded with an empty Images table.
    """
    if not rows:
        return
    table = Table(box=box.SIMPLE_HEAD,
                  title=f'{title} ({len(rows)})',
                  title_justify='left',
                  title_style='bold',
                  header_style='bold magenta',
                  pad_edge=False,
                  show_edge=False)
    for key, justify in columns:
        table.add_column(key.upper(), justify=justify, overflow='fold')
    for row in rows:
        table.add_row(*[Text(str(row[key]),
                             style=cell_style(kind, key, row[key]))
                        for key, _justify in columns])
    console.print()
    console.print(table)

def cell_style(kind, name, value):
    """
    The style one cell of a listing is printed in. A resource holding
    quota while doing nothing is marked, since in a long listing it is
    the one thing worth acting on.
    """
    if name == 'status' and value in DORMANT_STATES.get(kind, ()):
        return TONE_STYLES['warn']
    return None

def output_resource_rows(rows):
    """
    Print the resource rows as a table, one project to a line, with
    the regions added up.

    Added up because a line is read across: the figures region by
    region are what json and csv are for, and are said to be.
    """
    table = Table(box=box.SIMPLE_HEAD, header_style='bold magenta',
                  pad_edge=False, show_edge=False,
                  caption=('the same figures region by region, and the ssd '
                           'share of the volumes, are in --format json '
                           'and csv'),
                  caption_justify='left')
    table.add_column('PROJECT', justify='left')
    table.add_column('TYPE', justify='left')
    for title in RESOURCE_TOTALS_HEADERS:
        table.add_column(title, justify='right')
    for row in rows:
        table.add_row(row['project_name'], row['project_type'],
                      *resource_totals(row))
    console.print()
    console.print(table)
    console.print(f'{len(rows)} project(s)')

def resource_totals(row):
    """
    One project's figures with its regions added together, as the
    strings the table prints.
    """
    summed = {key: sum(value for name, value in row.items()
                       if name.endswith(f'_{column}'))
              for key, column in RESOURCE_COLUMNS}
    return [f"{row['num_users']}",
            f"{row['num_zones']}",
            f"{summed['instances']}",
            f"{summed['vcpus']}",
            f"{summed['ram_mb'] / 1024:.0f}",
            f"{summed['disk_gb']}",
            f"{summed['volumes']}",
            f"{summed['snapshots']}",
            f"{summed['hdd_gb'] + summed['ssd_gb']}",
            f"{summed['images']}"]

def output_csv(rows):
    """
    Write the resource rows as csv, for a spreadsheet to read.

    Every row has the same keys, so the first one names the columns.
    """
    if not rows:
        return
    writer = csv.DictWriter(sys.stdout, fieldnames=list(rows[0]),
                            dialect='unix')
    writer.writeheader()
    for row in rows:
        writer.writerow(row)

def output_telemetry(telemetry):
    """
    Print the telemetry period, the resource hours over it, then one
    chart per metric.
    """
    console.print()
    header = Text('Telemetry  ', style='bold')
    header.append(f"{telemetry['start']} to {telemetry['end']} UTC, "
                  f"{telemetry['instances']} instance(s)", style='dim')
    console.print(header)
    # Above everything they qualify: the charts and the counts under
    # them are of the regions that answered, and not of the project.
    for warning in telemetry_warnings(telemetry):
        console.print(Text(f'  {warning}', style=TONE_STYLES['warn']))
    # Before the instances are counted: a project that runs nothing
    # now may have run something during the period.
    output_usage(telemetry.get('usage') or {})
    if not telemetry['instances']:
        console.print(Text('  the project runs no instances', style='dim'))
        return
    for group, title, series in TELEMETRY_CHARTS:
        if group not in telemetry['groups']:
            continue
        scale = chart_scale(telemetry, series)
        if len(series) > 1:
            output_paired_chart(title, telemetry, series, scale)
            continue
        _label, key, style = series[0]
        output_chart(title, telemetry, key, style, scale)
    output_instances(telemetry)

def output_instances(telemetry):
    """
    Print what each instance used over the period, averaged, so that
    an instance doing nothing can be told from one doing the work.
    The project totals above say how much was used; this says by what.
    """
    rows = telemetry.get('per_instance') or []
    columns = instance_columns(telemetry)
    if not rows or not columns:
        return
    table = Table(box=box.SIMPLE_HEAD,
                  title=f'Per instance, {INSTANCE_AVERAGED}',
                  title_justify='left',
                  title_style='bold',
                  caption=instance_caption(columns, telemetry),
                  caption_justify='left',
                  header_style='bold magenta',
                  pad_edge=False,
                  show_edge=False)
    table.add_column('INSTANCE', justify='left')
    table.add_column('REGION', justify='left')
    for title, _series, _scale, unit in columns:
        table.add_column(f'{title.upper()}{unit}', justify='right')
    for row in rows:
        cells = [Text(row['name']), Text(row['region'])]
        for _title, series, scale, _unit in columns:
            cells.append(Text(instance_figure(telemetry, row, series, scale)))
        table.add_row(*cells)
        for disk in row['disks']:
            # Indented under the instance and dimmed, so that reading
            # down the first column still reads the instances.
            table.add_row(Text(f"  {disk['label']}", style='dim'),
                          Text(''),
                          *[Text(figure) for figure in
                            disk_figures(telemetry, row, disk, columns)])
    console.print()
    console.print(table)
    output_idle_note(telemetry)

def output_idle_note(telemetry):
    """
    Print what the idle instances are, under the table they belong to:
    the line that says it, and then the names one to a line where
    there are more of them than the line itself carries.
    """
    note, names = idle_note(telemetry)
    if not note:
        return
    console.print(Text(f'  {note}', style=TONE_STYLES['warn']))
    for name in names:
        console.print(Text(f'    {BULLET} {name}',
                           style=TONE_STYLES['warn']))

def instance_columns(telemetry):
    """
    The chart groups the per instance table has a column for, as
    (title, series, scale, heading).

    Each is read in the unit its chart is drawn in, so that a figure
    here and the chart above it can be held against one another.
    """
    columns = []
    for group, title, series in TELEMETRY_CHARTS:
        if group not in (telemetry.get('groups') or []):
            continue
        scale = chart_scale(telemetry, series)
        columns.append((title, series, scale,
                        f" ({scale['unit']})" if scale['unit'] else ''))
    return columns

def instance_caption(columns, telemetry, averaged=False):
    """
    Say which way round a column of two series is read, for the
    columns that hold two; that every figure is an average, where the
    rendering has not already said it above the table; and how to read
    the lines under an instance, where there are any.

    The clauses are one lowercase list rather than sentences, so that
    each reads as another thing said about the columns: 'disk as read
    / write, network as in / out, each averaged over the period'.
    """
    clauses = [f"{title.lower()} as "
               f"{' / '.join(label for label, _k, _s in series)}"
               for title, series, _scale, _unit in columns if len(series) > 1]
    if averaged:
        clauses.append(f'each {INSTANCE_AVERAGED}' if clauses
                       else INSTANCE_AVERAGED)
    if any(row['disks'] for row in telemetry.get('per_instance') or []):
        clauses.append('an instance line reads the disk it boots from, '
                       'and the lines under it its other disks, each '
                       'named by the volume attached there now')
    return ', '.join(clauses)

def split_column(series):
    """
    Whether a column is reported per device, and so has a figure to
    put on the line of one disk.
    """
    return any(key in SPLIT_SERIES for _label, key, _style in series)

def disk_figures(telemetry, row, disk, columns):
    """
    What one disk puts in each column of the per instance table: its
    own figures where the column is split by device, and nothing where
    the column is the whole of the instance and belongs to the line
    above.
    """
    return [instance_figure(telemetry, row, series, scale,
                            device=disk['device'])
            if split_column(series) else ''
            for _title, series, scale, _unit in columns]

def instance_figure(telemetry, row, series, scale, device=None):
    """
    One instance's average for one chart, in the chart's own unit. A
    chart of two series gives both, in the order it draws them.

    A series that is split by device is read for one device: the disk
    named, or the disk the instance boots from where none is named.
    The rest are read for the instance as a whole, which is the sum
    over whatever devices it has.
    """
    figures = []
    for _label, key, _style in series:
        found = series_figure(telemetry, key, row, device)
        figures.append(NO_FIGURE if not found
                       else format_value(found['average'] / scale['divisor']))
    return ' / '.join(figures)

def series_figure(telemetry, key, row, device):
    """
    The figures one line of the per instance table reads for one
    series: a device's own where the series is split and the device is
    known, and the instance's otherwise.

    An instance whose root disk nova did not name has no figures of
    its own in a split column: every disk it has is reported under it
    instead, and a figure on its line would be one of them without
    saying which.
    """
    collected = telemetry.get(key) or {}
    if key not in SPLIT_SERIES:
        return (collected.get('instances') or {}).get(row['id'])
    wanted = device or row['root_device']
    if not wanted:
        return None
    return ((collected.get('devices') or {}).get(row['id']) or {}).get(wanted)

def idle_note(telemetry):
    """
    What to say about the instances that did next to nothing with the
    vcpus they hold, as (line, names), or ('', []) where none of them
    was idle.

    Up to TELEMETRY_IDLE_INLINE of them are named in the line itself,
    which is how most projects read. Past that the line counts them
    and hands the names back for the rendering to set one to a line,
    where a sentence naming them all would run on.

    Only an instance that reported cpu measures can be called idle:
    one that reported none was not measured to be doing nothing, and
    is reported as not running instead if that is what it is.
    """
    found = (telemetry.get('cpu') or {}).get('instances') or {}
    rows = telemetry.get('per_instance') or []
    idle = [instance_label(row, rows) for row in rows
            if row['vcpus'] and found.get(row['id'])
            and found[row['id']]['average'] / row['vcpus']
            < TELEMETRY_IDLE_RATIO]
    if not idle:
        return '', []
    under = (f'averaged under {TELEMETRY_IDLE_RATIO * 100:.0f}% of the '
             'vcpus')
    if len(idle) > TELEMETRY_IDLE_INLINE:
        return f'{len(idle)} instances {under} they hold:', idle
    held = 'it holds' if len(idle) == 1 else 'they hold'
    return f'{join_names(idle)} {under} {held}', []

def instance_label(row, rows):
    """
    How to name one instance where it has to stand on its own, away
    from the region column of a table. A name that is used in more
    than one region is qualified by the region, since nothing stops
    two regions each holding a 'web01'.
    """
    if sum(1 for other in rows if other['name'] == row['name']) > 1:
        return f"{row['name']} ({row['region']})"
    return row['name']

def join_names(names):
    """Join names into a phrase: 'a', 'a and b', or 'a, b and c'."""
    if len(names) < 3:
        return ' and '.join(names)
    return f"{', '.join(names[:-1])} and {names[-1]}"

def output_usage(usage):
    """
    Print the resource hours as a table, a measure to a row and a
    region to a column.
    """
    grid = usage_grid(usage)
    if not grid:
        return
    table = Table(box=box.SIMPLE_HEAD,
                  title='Resource hours',
                  title_justify='left',
                  title_style='bold',
                  header_style='bold magenta',
                  pad_edge=False,
                  show_edge=False)
    table.add_column('MEASURE', justify='left')
    for region in grid['regions']:
        table.add_column(region.upper(), justify='right')
    if grid['totals']:
        table.add_column('TOTAL', justify='right')
    for row in grid['rows']:
        cells = [Text(row['label'])] + [Text(cell) for cell in row['cells']]
        if grid['totals']:
            cells.append(Text(row['total'], style='bold'))
        table.add_row(*cells)
    console.print()
    console.print(table)
    if grid['note']:
        console.print(Text(f"  {grid['note']}", style='dim'))

def output_chart(title, telemetry, key, style, scale):
    """
    Draw one metric as a column chart of block glyphs, one column per
    time bucket. A bucket where nothing reported is left blank rather
    than drawn as zero, so a gap in the data does not look like an idle
    project.

    A chart with a ceiling - the vcpus or the memory the project had
    allocated - is drawn under it and scaled to it, so that the height
    of a column is the share of what the project had that was in use,
    but only while the two are within CEILING_MAX_RATIO of each other.
    The scale and the unit come from the chart's group, so that two
    charts of one group can be compared.
    """
    console.print()
    series = telemetry.get(key) or {}
    values = [None if value is None else value / scale['divisor']
              for value in series.get('values') or []]
    present = [value for value in values if value is not None]
    if not series.get('collected'):
        # Gnocchi may leave a resource out of an aggregates answer
        # altogether when it has nothing to say about it, so this
        # cannot tell a metric nobody collects from one with no
        # measures in the period. The message covers both.
        output_no_chart(title, telemetry, key,
                        f"gnocchi returned no {series.get('metric', key)} "
                        "for this project's instances in this period")
        return
    if not present:
        output_no_chart(title, telemetry, key,
                        f"gnocchi has no {series['metric']} measures in "
                        'this period')
        return

    unit = scale['unit']
    top = scale['top']
    width = chart_width()
    ceiling = resample([None if value is None else value / scale['divisor']
                        for value in ceiling_values(telemetry, key)], width)
    marks = ceiling_cells(ceiling, top)
    columns = resample(values, width)
    bars = chart_rows(columns, top)
    # The legend is only earned if a ceiling mark lands somewhere no bar
    # already covers. A project using all it has reaches the top row and
    # keeps those cells, and then there is no dashed line to explain.
    drawn = any(bars[row][column] == CHART_BLOCKS[0]
                for row, cells in enumerate(marks) for column in cells)

    head = Text(f'{title}  ', style=f'bold {style}')
    # The long form first, the terse one when the terminal is too
    # narrow for it, since a wrapped heading is hard to scan past.
    subject = (f"project total in {unit}, from {series['metric']} on "
               f"{series['reporting']} of {telemetry['instances']} instances")
    if len(title) + 2 + len(subject) > console.width:
        subject = (f"{unit}, {series['metric']}, "
                   f"{series['reporting']}/{telemetry['instances']} instances")
    head.append(subject, style='dim')
    ceiling_metric = (telemetry.get(CHART_CEILINGS.get(key))
                      or {}).get('metric')
    legend = f'  {CHART_CEILING * 3} {ceiling_metric} allocated' \
        if drawn else ''
    # Only if it fits: the legend wrapping onto a line of its own reads
    # worse than leaving it out, since the ceiling is drawn in its own
    # colour anyway.
    if legend and len(title) + 2 + len(subject) + len(legend) <= console.width:
        head.append(legend, style=CEILING_STYLE)
    console.print(head)

    labels = [format_value(top), format_value(0)]
    gutter = max(len(label) for label in labels)
    for row, line in enumerate(bars):
        label = labels[0] if row == 0 else ''
        console.print(Text(f'{label:>{gutter}} ┤', style='dim')
                      + chart_line(line, marks[row], style))
    console.print(Text(f'{labels[1]:>{gutter}} ┼' + '─' * width,
                       style='dim'))
    console.print(Text(' ' * (gutter + 2)
                       + axis_labels(telemetry['start'], telemetry['end'],
                                     width),
                       style='dim'))

    average = sum(present) / len(present)
    summary = (f'min {format_value(min(present))}   '
               f'avg {format_value(average)}   '
               f'max {format_value(max(present))} {unit}')
    for clause in chart_clauses(telemetry, key, average):
        # Only while they fit: a wrapped summary line reads worse than
        # one without a note the chart already implies. Stop at the
        # first that does not, rather than reordering them.
        extra = f'   ·   {clause}'
        if gutter + 2 + len(summary) + len(extra) > console.width:
            break
        summary += extra
    console.print(Text(' ' * (gutter + 2) + summary, style='dim'))

def output_paired_chart(title, telemetry, series, scale):
    """
    Draw two series against one another as one chart: the first above
    the axis and the second below it, sharing the scale and the unit.

    Each series gets half the rows of a single series chart, and a
    cell can only be filled whole or by half, so a series resolves to
    eight steps rather than sixty four. The shape and the comparison
    are what the chart is for; the summary lines under it carry the
    figures exactly.

    Which series is which is read from the chart without colour, so
    the chart survives being redirected to a file the way the rest of
    the report does.
    """
    console.print()
    found = [telemetry.get(key) or {} for _label, key, _style in series]
    drawn = [[None if value is None else value / scale['divisor']
              for value in (one.get('values') or [])] for one in found]
    if not any(one.get('collected') for one in found):
        metrics = ' or '.join(one.get('metric', key)
                              for one, (_l, key, _s) in zip(found, series))
        output_no_chart(title, telemetry, series[0][1],
                        f"gnocchi returned no {metrics} for this project's "
                        'instances in this period')
        return

    unit = scale['unit']
    top = scale['top']
    width = chart_width()
    console.print(pair_head(title, series, unit))

    gutter = max(len(format_value(top)), len(format_value(0)))
    for row, (axis, line, style) in enumerate(pair_body(series, drawn, top,
                                                        width)):
        if row == PAIR_HEIGHT:
            console.print(Text(f'{format_value(0):>{gutter}} ┼'
                               + '─' * width, style='dim'))
        console.print(Text(f'{axis:>{gutter}} ┤', style='dim')
                      + Text(line, style=style))
    console.print(Text(' ' * (gutter + 2)
                       + axis_labels(telemetry['start'], telemetry['end'],
                                     width),
                       style='dim'))
    naming = max(len(name) for name, _key, _style in series)
    for index, (name, key, style) in enumerate(series):
        line = Text(' ' * (gutter + 2))
        line.append(f'{name:<{naming}}  ', style=style)
        line.append(pair_summary(telemetry, key, drawn[index], unit,
                                 console.width - gutter - naming - 4),
                    style='dim')
        console.print(line)

def pair_body(series, drawn, top, width):
    """
    The rows of a paired chart as (axis label, glyphs, style), the
    series above the axis first.

    Only the two rows furthest from the axis carry a label, and both
    carry the same one: the axis runs from the top of the scale down
    to zero and back out to the top of it again.
    """
    label = format_value(top)
    rows = []
    for index, (_name, _key, style) in enumerate(series):
        upward = index == 0
        lines = pair_lines(resample(drawn[index], width), top, upward)
        rows += [(label if row == (0 if upward else len(lines) - 1) else '',
                  line, style)
                 for row, line in enumerate(lines)]
    return rows

def pair_head(title, series, unit):
    """
    The heading of a paired chart, which has to say which series is
    above the axis and which is below, since a chart redirected to a
    file has no colour left to say it with.
    """
    names = [(name, style) for name, _key, style in series]
    head = Text(f'{title}  ', style='bold')
    long_form = (f'project total in {unit}, {names[0][0]} above the axis '
                 f'and {names[1][0]} below')
    if len(title) + 2 + len(long_form) > console.width:
        head.append(f'{unit}, ', style='dim')
        head.append(names[0][0], style=names[0][1])
        head.append(' up / ', style='dim')
        head.append(names[1][0], style=names[1][1])
        head.append(' down', style='dim')
        return head
    head.append(f'project total in {unit}, ', style='dim')
    head.append(names[0][0], style=names[0][1])
    head.append(' above the axis and ', style='dim')
    head.append(names[1][0], style=names[1][1])
    head.append(' below', style='dim')
    return head

def pair_summary(telemetry, key, values, unit, room):
    """
    The figures of one series of a paired chart, which is too coarse
    to be read for them, or why the series has none. `room` is how
    many columns are left for the line after the series name.
    """
    found = telemetry.get(key) or {}
    present = [value for value in values if value is not None]
    if not present:
        return f"no {found.get('metric', key)} measures in this period"
    average = sum(present) / len(present)
    summary = (f'min {format_value(min(present))}   '
               f'avg {format_value(average)}   '
               f'max {format_value(max(present))} {unit}')
    for clause in chart_clauses(telemetry, key, average):
        # Only while they fit, the way a single series chart stops at
        # the first clause that does not.
        extra = f'   ·   {clause}'
        if len(summary) + len(extra) > room:
            break
        summary += extra
    return summary

def pair_lines(columns, top, upward):
    """
    One series of a paired chart as rows of glyphs, in the order they
    are printed: for the series above the axis the row furthest from
    it first, for the one below the axis the row nearest it first.

    Anything above zero is given at least one step, the way a single
    series chart gives it at least one eighth, so that a quiet series
    shows as a sliver rather than as a gap in the data.
    """
    steps = PAIR_HEIGHT * 2
    scale = steps / top if top > 0 else 0
    heights = []
    for value in columns:
        if value is None or value <= 0:
            heights.append(0)
        else:
            heights.append(min(steps, max(1, round(value * scale))))
    part = PAIR_UP if upward else PAIR_DOWN
    distances = (range(PAIR_HEIGHT, 0, -1) if upward
                 else range(1, PAIR_HEIGHT + 1))
    return [''.join(pair_cell(height, distance, part) for height in heights)
            for distance in distances]

def pair_cell(height, distance, part):
    """
    One cell of a paired chart, in the row `distance` rows from the
    axis: filled whole, filled by half from the axis side, or blank.
    """
    if height >= distance * 2:
        return PAIR_FULL
    if height == distance * 2 - 1:
        return part
    return ' '

def chart_scale(telemetry, series):
    """
    The y axis that the series of one chart share: the divisor that
    converts the collected values to the unit they are drawn in, that
    unit, and the top of the axis.

    The axis goes to the measured peak, or to the ceiling when the peak
    is within CEILING_MAX_RATIO of it, so that a chart is only given
    over to headroom when the project is using enough of what it has
    for the headroom to be the interesting part.

    A byte rate is collected in B/s and given whichever multiple of a
    byte puts the group's peak above 1, so that read and write stay
    comparable.
    """
    peak = 0.0
    ceiling_peak = 0.0
    unit = ''
    for _label, key, _style in series:
        found = telemetry.get(key) or {}
        unit = found.get('unit') or unit
        values = [value for value in (found.get('values') or [])
                  if value is not None]
        if values:
            peak = max(peak, max(values))
        ceiling = [value for value in ceiling_values(telemetry, key)
                   if value is not None]
        if ceiling:
            ceiling_peak = max(ceiling_peak, max(ceiling))
    peak = ceiling_peak if 0 < ceiling_peak <= peak * CEILING_MAX_RATIO \
        else peak
    if unit == 'B/s':
        for divisor, label in BYTE_UNITS:
            if peak >= divisor:
                return {'divisor': divisor, 'unit': label,
                        'top': peak / divisor}
    return {'divisor': 1, 'unit': unit, 'top': peak}

def ceiling_values(telemetry, key):
    """
    The series to draw as a ceiling over this chart, or an empty list
    for a chart that has none.
    """
    ceiling = telemetry.get(CHART_CEILINGS.get(key)) or {}
    if not ceiling.get('collected'):
        return []
    values = ceiling.get('values') or []
    return values if any(value is not None for value in values) else []

def ceiling_cells(ceiling, top):
    """
    Which columns of each chart row hold the ceiling, top row first.
    The ceiling is marked in the row its value falls in, so it sits
    just above a column that fills everything the project had.

    A ceiling above the top of the axis is left out rather than drawn
    along the top row, where it would claim a level it is not at. That
    is what happens to a chart the axis was not scaled to the ceiling
    for, and the summary line reports the proportion instead.
    """
    rows = [set() for _ in range(CHART_HEIGHT)]
    if not ceiling or top <= 0:
        return rows
    scale = (CHART_HEIGHT * 8) / top
    for column, value in enumerate(ceiling):
        if value is None or value <= 0 or value > top:
            continue
        eighths = max(1, round(value * scale))
        if eighths > CHART_HEIGHT * 8:
            continue
        rows[CHART_HEIGHT - 1 - (eighths - 1) // 8].add(column)
    return rows

def chart_line(line, marks, style):
    """
    Style one row of a chart: the bars in the metric's own colour, and
    the ceiling drawn into the cells of this row that no bar reaches.
    A bar that has grown up to the ceiling keeps the cell, since that
    is the project using everything it has.
    """
    text = Text()
    for column, char in enumerate(line):
        if char == CHART_BLOCKS[0] and column in marks:
            text.append(CHART_CEILING, style=CEILING_STYLE)
        else:
            text.append(char, style=style)
    return text

def output_no_chart(title, telemetry, key, reason):
    """
    Say why a chart was not drawn, and still report whatever the
    summary would have added, so that a missing metric does not hide a
    figure the report does have.
    """
    console.print(Text(f'{title}: {reason}', style='dim'))
    for clause in chart_clauses(telemetry, key, None):
        console.print(Text(f'  {clause}', style='dim'))

def chart_reference(telemetry, key):
    """
    What the project had allocated for this chart, to put the measured
    use in proportion. A ceiling series covers the whole period, so its
    mean is preferred over the flavors of the instances running now,
    which is only a snapshot of what the project holds today.
    """
    if key not in CHART_SNAPSHOTS:
        return None, 0.0
    label, field, field_scale = CHART_SNAPSHOTS[key]
    ceiling = [value for value in ceiling_values(telemetry, key)
               if value is not None]
    if ceiling:
        return label, sum(ceiling) / len(ceiling)
    return label, telemetry[field] * field_scale

def chart_clauses(telemetry, key, average):
    """
    The notes added to a chart's summary line, in the order they are
    worth keeping: how much of what the project had allocated was in
    use, and, for memory, what the guests themselves report using.

    The guest figure has no line of its own because it measures
    something else - memory in use as seen from inside the instance,
    where the chart shows what the hypervisor has committed to it - and
    because a third series inside the bars could not be drawn with
    these glyphs anyway.
    """
    clauses = []
    label, reference = chart_reference(telemetry, key)
    if reference > 0 and average is not None:
        clauses.append(f'avg {average / reference * 100:.0f}% of '
                       f'{format_value(reference)} {label}')
    if key == 'memory_resident':
        guest = telemetry.get('memory_usage') or {}
        values = [value for value in (guest.get('values') or [])
                  if value is not None]
        if values:
            clause = (f'guests report avg '
                      f"{format_value(sum(values) / len(values))} "
                      f"{guest['unit']} in use")
            # The guest figure is a total over fewer instances than the
            # chart whenever one of them does not collect it, so say so
            # rather than inviting a comparison of unequal totals.
            if guest['reporting'] < telemetry['instances']:
                clause += f" ({guest['reporting']} of {telemetry['instances']})"
            clauses.append(clause)
    return clauses

def chart_rows(columns, peak):
    """
    Render the columns as CHART_HEIGHT rows of block glyphs, top row
    first. A column is scaled to eighths of a row, and anything above
    zero is given at least one eighth, so a small but real value shows
    as a sliver instead of as nothing.
    """
    scale = (CHART_HEIGHT * 8) / peak if peak > 0 else 0
    rows = []
    for row in range(CHART_HEIGHT - 1, -1, -1):
        line = []
        for value in columns:
            if value is None:
                line.append(' ')
                continue
            total = max(1, round(value * scale)) if value > 0 else 0
            eighths = min(8, max(0, total - row * 8))
            line.append(CHART_BLOCKS[eighths])
        rows.append(''.join(line))
    return rows

def resample(values, width):
    """
    Squeeze the bucket series into `width` columns by averaging, for a
    terminal narrower than TELEMETRY_BUCKETS. A column is None only
    where every bucket in it is.
    """
    if width >= len(values):
        return values
    columns = []
    for index in range(width):
        chunk = values[int(index * len(values) / width):
                       int((index + 1) * len(values) / width)]
        present = [value for value in chunk if value is not None]
        columns.append(sum(present) / len(present) if present else None)
    return columns

def chart_width():
    """
    How many columns a chart gets: the console width less the y axis
    gutter, capped so that a very wide terminal does not stretch the
    series past the resolution it was collected at.
    """
    return max(20, min(CHART_MAX_WIDTH, TELEMETRY_BUCKETS, console.width - 10))

def axis_labels(start, end, width):
    """The period ends under the two ends of the x axis."""
    pad = width - len(start) - len(end)
    if pad < 2:
        return start
    return f'{start}{" " * pad}{end}'

def format_value(value):
    """
    Format a telemetry value for a label: two decimals while the
    numbers are small, none once they are large enough that the
    decimals are noise.
    """
    return f'{value:.0f}' if abs(value) >= 100 else f'{value:.2f}'

def format_count(count):
    """
    Format a resource count for the metadata block: a plain number for
    a global resource, or 'n (region)' per region for a regional one.
    """
    if not isinstance(count, dict):
        return str(count)
    return ', '.join(f'{value} ({region})'
                     for region, value in sorted(count.items()))

def quota_fraction(quota):
    """
    How much of a quota is in use, as a fraction, or None when the
    quota is unlimited and there is no whole to be a part of.

    Above 1 when the use is over the limit, which is what a project
    looks like after its quota has been lowered under it. A limit of
    zero has no fraction to speak of, so any use of it counts as full.
    """
    limit = quota['limit']
    if limit is None or limit < 0:
        return None
    if not limit:
        return 1.0 if quota['used'] else 0.0
    return quota['used'] / limit

def format_quota(quota, divisor):
    """
    A quota as the amount in use out of the limit, in the unit its
    label names.
    """
    used = format_quota_value(quota['used'], divisor)
    if quota['limit'] is None or quota['limit'] < 0:
        return f'{used}, no limit'
    return f'{used} of {format_quota_value(quota["limit"], divisor)}'

def format_quota_value(value, divisor):
    """
    One quota figure in the unit its label names, without decimals it
    does not need. Memory is counted in MiB and reported in GiB, where
    a project granted 4096 reads as 4 and one granted 1536 as 1.5.
    """
    scaled = value / divisor
    return f'{scaled:.0f}' if scaled == int(scaled) else f'{scaled:.1f}'

#---------------------------------------------------------------------
# PDF output
#
# The same report dict the terminal output and --format json read, laid
# out as html and rendered by weasyprint. The scale, the ceiling and
# the summary clauses come from the functions the terminal charts use,
# so the two renderings cannot drift apart in what they claim.
#---------------------------------------------------------------------
def output_pdf(report, path):
    """Write the report to a pdf file."""
    try:
        with open(path, 'wb') as out:
            out.write(render_pdf(report))
    except OSError as exc:
        himutils.fatal(f'could not write {path}: {exc}')
    console.print(f'wrote {path}')

def render_pdf(report):
    """
    The report as a pdf document, in memory: written to a file by the
    project action, attached to a mail by the mail action.

    The template is given a view model rather than the raw report: the
    charts are already svg, and every figure is already a string, so
    that the template only places things and no arithmetic happens in
    jinja.
    """
    env, html = pdf_tools()
    template = env.get_template(PDF_TEMPLATE)
    # base_url lets the template reach the logo by a path relative to
    # the repo, and weasyprint refuses to guess one.
    return html(string=template.render(**pdf_view(report)),
                base_url=himutils.get_abs_path('.')).write_pdf()

def pdf_tools():
    """
    The jinja environment the template is rendered in, and the class
    weasyprint lays it out with.

    Imported here rather than at the top of the script because a run
    that makes no pdf should not pay for loading them, and because
    weasyprint is the one import this script has that can be missing
    on a host that never makes one.
    """
    try:
        from jinja2 import Environment, FileSystemLoader, select_autoescape
        from weasyprint import HTML
    except ImportError as exc:
        himutils.fatal('a pdf report needs weasyprint, which needs the '
                       f'pango system library and a font package: {exc}. '
                       'See the README.')
    return (Environment(loader=FileSystemLoader(himutils.get_abs_path('.')),
                        autoescape=select_autoescape(['html', 'j2']),
                        trim_blocks=True, lstrip_blocks=True),
            HTML)

def pdf_view(report):
    """
    Everything the template places, named as it names it.

    Built here rather than in the template so that every figure
    reaches jinja as a string and every heading with its number: no
    arithmetic happens in the layout, and the pdf cannot come to
    disagree with the terminal about what it is reporting.
    """
    telemetry = report.get('telemetry') or {}
    resources = pdf_resources(report)
    instances = pdf_instances(telemetry)
    usage = usage_grid(telemetry.get('usage') or {})
    quotas = pdf_quotas(report.get('quotas') or {})
    notes = quota_notes(report.get('quotas') or {})
    charts = pdf_charts(telemetry)
    tables = pdf_tables(report)
    return {'metadata': report['metadata'],
            'logo': pdf_graphic(PDF_LOGO),
            'mark': pdf_graphic(PDF_MARK),
            'headline': pdf_headline(report),
            'facts': pdf_facts(report['metadata']),
            'fields': pdf_fields(report['metadata']),
            'users': pdf_users(report),
            'resources': resources,
            'quotas': quotas,
            'quota_notes': notes,
            'tables': tables,
            'telemetry': report.get('telemetry'),
            'warnings': telemetry_warnings(telemetry),
            'charts': charts,
            'instances': instances,
            'usage': usage,
            'sections': pdf_outline(resources, quotas, charts, tables,
                                    {'usage': usage,
                                     'per-instance': instances}),
            'generated': fmt_time(datetime.now(timezone.utc))}

def pdf_outline(resources, quotas, charts, tables, telemetry):
    """
    Number the sections of the pdf and give every heading an anchor.

    The headings and the table of contents are numbered from this one
    structure, so the two cannot come to disagree. The page numbers are
    left to css: an entry in the contents links to the anchor of its
    heading, and weasyprint resolves target-counter() once it knows
    which page the heading landed on.

    A section nothing belongs to is left out, and so is a subsection:
    a report without telemetry is numbered 1, 2 rather than 1, 3. Each
    chart and table is stamped with the number and anchor of its own
    subsection, since the template lays those out in a loop and cannot
    look them up.
    """
    holds = {'info': [('project', 'Project')]
                     + ([('resources', 'Resources')] if resources else [])
                     + ([('quotas', 'Quotas')] if quotas else []),
             'telemetry': ([('usage', 'Resource hours')]
                           if telemetry['usage'] else [])
                          + [(chart['group'], chart['title'])
                             for chart in charts]
                          + ([('per-instance', 'Per instance')]
                             if telemetry['per-instance'] else []),
             'lists': [(table['key'], table['title'])
                       for table in tables]}
    # Keyed by the section and the subsection each belongs to: a chart
    # and a table can go by the same name, as 'instances' does.
    carriers = {('telemetry', chart['group']): chart for chart in charts}
    carriers.update({('lists', table['key']): table for table in tables})
    sections = {}
    for key, title in PDF_SECTIONS:
        if not holds[key]:
            continue
        number = len(sections) + 1
        heads = {}
        for index, (part, name) in enumerate(holds[key], start=1):
            head = {'number': f'{number}.{index}',
                    'title': name,
                    'anchor': f'sec-{key}-{part}'}
            heads[part] = head
            carrier = carriers.get((key, part))
            if carrier is not None:
                carrier['number'] = head['number']
                carrier['anchor'] = head['anchor']
        sections[key] = {'number': str(number),
                         'title': title,
                         'anchor': f'sec-{key}',
                         'heads': heads}
    return sections

def pdf_graphic(path):
    """
    A graphic for the template to place, or nothing if it is not there.

    weasyprint would leave a gap and a warning for a file it cannot
    fetch, which is a poor way for a report to tell anyone that an
    install is incomplete.
    """
    return path if os.path.isfile(himutils.get_abs_path(path)) else None

def pdf_headline(report):
    """
    The title of the pdf and the line that goes under it.

    That line says what the report covers, which is two things at
    once: the lists and the quotas are the project as it stands, while
    the telemetry covers a period that is over. Both are named, so
    that no figure can be read as being about the wrong time.
    """
    period = (report.get('telemetry') or {}).get('period')
    standing = f'as of {long_date(datetime.now(timezone.utc))}'
    return {'title': f"Usage report for {report['metadata']['name']}",
            'covers': (f'Telemetry for {period} {CLAUSE_DOT} '
                       f'resources {standing}'
                       if period else f'Resources {standing}')}

def pdf_facts(metadata):
    """
    The few facts a reader wants before any other, laid across the
    head of the section: what kind of project this is, whose it is,
    since when, and how long it has left.

    A project that is not enabled says so here as well, since a
    disabled project explains everything else on the page.
    """
    label, note, tone = expiry_note(metadata['enddate'])
    facts = [{'label': 'Type', 'value': metadata['type']},
             {'label': 'Organization', 'value': metadata['org']},
             {'label': 'Created', 'value': metadata['created']},
             {'label': label, 'value': metadata['enddate'],
              'note': note, 'tone': tone}]
    if not metadata['enabled']:
        facts.append({'label': 'Status', 'value': 'disabled',
                      'tone': 'alarm'})
    return facts

def expiry_note(enddate):
    """
    How to head and how to read a project's end date: 'in 18 days'
    takes no working out, where a date three weeks off does, and that
    is what the reader of the report is after.

    Counted in whole days from today, so that a date tomorrow is one
    day off whatever the hour. A date that cannot be read, and the
    absence of one, get no note at all rather than a guess.
    """
    try:
        end = datetime.strptime(str(enddate)[:10], '%Y-%m-%d').date()
    except ValueError:
        return 'Expires', '', ''
    days = (end - datetime.now(timezone.utc).date()).days
    if days < 0:
        return 'Expired', f'{-days} days ago', 'alarm'
    if days == 0:
        return 'Expires', 'today', 'alarm'
    return ('Expires', f'in {days} days',
            'warn' if days <= PDF_EXPIRY_SOON else '')

def pdf_fields(metadata):
    """
    The rest of the project's own fields, as (label, value) in the
    printed order. What a reader would write down to ask about the
    project: who answers for it, who may reach it, and its id.
    """
    accesses = metadata['accesses']
    return [('Admin', metadata['admin']),
            ('Contact', metadata['contact']),
            ('Accesses', ', '.join(accesses) if accesses else '(none)'),
            ('Project ID', metadata['id'])]

def pdf_users(report):
    """
    The users by role, in ROLE_LABELS order, with any role keystone has
    that this script does not know about kept at the end rather than
    quietly dropped - the same rule output_metadata() follows.
    """
    labels = dict(ROLE_LABELS)
    known = [role for role, _label in ROLE_LABELS]
    order = known + [role for role in report['users'] if role not in known]
    return [(labels.get(role, role.capitalize()), report['users'][role])
            for role in order if role in report['users']]

def pdf_resources(report):
    """
    What the project runs, as a count of each kind of resource in each
    region, with a total where there is more than one region.

    The counts come from the counting pass when the report has one and
    are tallied from the listings when it does not, so that the
    summary is there whether or not every resource is listed in full
    further down. A kind the project has none of is still a row, since
    'none' is an answer the reader came for.
    """
    counts = report.get('counts') or {}
    used = sorted(regions)
    rows = []
    # A total is worth a column of its own once there is more than one
    # region to add up, and is the only place a resource that belongs
    # to no region has to be counted.
    totals = len(used) > 1
    for key, label in PDF_RESOURCE_ROWS:
        tally = counts.get(key)
        if tally is None and key in report:
            tally = resource_tally(report[key], key)
        if tally is None:
            continue
        if key in PDF_GLOBAL_RESOURCES:
            # Not a regional resource: counted once, and the region
            # columns left empty rather than filled with a number that
            # would be the same in each.
            rows.append({'label': label, 'cells': [''] * len(used),
                         'total': str(tally)})
            totals = True
        else:
            rows.append({'label': label,
                         'cells': [str(tally.get(region, 0))
                                   for region in used],
                         'total': str(sum(tally.values()))})
    if not rows:
        return None
    return {'regions': used, 'rows': rows, 'totals': totals,
            'notes': dormant_notes(report.get('dormant') or {})}

def resource_tally(rows, key):
    """Count listed resources, per region unless the kind is global."""
    if key in PDF_GLOBAL_RESOURCES:
        return len(rows)
    tally = {}
    for row in rows:
        tally[row['region']] = tally.get(row['region'], 0) + 1
    return tally

def quota_notes(quotas):
    """
    What to say under the quotas, as a note for each thing there is to
    say about them.

    Only where the project has a quota on a volume type: that is the
    one read as an allowance of its own when it is not, and a project
    without it has nothing to be told.
    """
    if any(key in fields for fields in quotas.values()
           for key in QUOTA_VOLUME_TYPE):
        return [QUOTA_TYPE_NOTE]
    return []

def pdf_quotas(quotas):
    """
    The quotas as a grid: one row per region, one column per quota any
    region grants, with every pie drawn and every figure formatted.

    A region without one of the quotas gets an empty cell rather than
    having the rest shifted along, so that the rows line up and the
    same quota is read down a column.
    """
    granted = [key for key, _label, _divisor in QUOTA_FIELDS
               if any(key in fields for fields in quotas.values())]
    blocks = []
    for region in sorted(quotas):
        pies = []
        for key, label, divisor in QUOTA_FIELDS:
            if key not in granted:
                continue
            quota = quotas[region].get(key)
            if quota is None:
                pies.append(None)
                continue
            fraction = quota_fraction(quota)
            warning, tone = quota_warning(fraction)
            pies.append({'label': label,
                         'svg': pie_svg(fraction, tone),
                         'amount': format_quota(quota, divisor),
                         'percent': ('' if fraction is None
                                     else f'{fraction * 100:.0f}%'),
                         'warning': warning,
                         'tone': tone})
        if any(pies):
            blocks.append({'region': region, 'pies': pies})
    return blocks

def pie_svg(fraction, tone=''):
    """
    Draw one quota as a pie: the part in use out of the whole quota,
    filled in the colour of its warning where it has one.

    An unlimited quota is drawn as an empty circle, since it has no
    whole to fill, and the figure under it says so. Use beyond the
    limit fills the pie, there being no way to draw more than the whole
    of one, so there too the figure carries the real number.
    """
    used_colour = PIE_TONE_COLOURS.get(tone, PIE_USED_COLOUR)
    centre = PIE_SIZE / 2
    parts = [f'<svg viewBox="0 0 {PIE_SIZE} {PIE_SIZE}" class="pie">',
             f'<circle cx="{centre}" cy="{centre}" r="{PIE_RADIUS}" '
             f'fill="{PIE_FREE_COLOUR}"/>']
    if fraction is not None and fraction >= 1.0:
        parts.append(f'<circle cx="{centre}" cy="{centre}" '
                     f'r="{PIE_RADIUS}" fill="{used_colour}"/>')
    elif fraction:
        # Clockwise from twelve o'clock, as a pie is read.
        angle = 2 * math.pi * fraction
        x = centre + PIE_RADIUS * math.sin(angle)
        y = centre - PIE_RADIUS * math.cos(angle)
        large = 1 if fraction > 0.5 else 0
        parts.append(f'<path d="M {centre},{centre} '
                     f'L {centre},{centre - PIE_RADIUS} '
                     f'A {PIE_RADIUS},{PIE_RADIUS} 0 {large},1 '
                     f'{x:.2f},{y:.2f} Z" fill="{used_colour}"/>')
    # The outline goes on top, so that a full pie keeps an edge.
    parts.append(f'<circle cx="{centre}" cy="{centre}" r="{PIE_RADIUS}" '
                 f'fill="none" stroke="{PIE_EDGE_COLOUR}" '
                 f'stroke-width="1"/>')
    parts.append('</svg>')
    return ''.join(parts)

def pdf_tables(report):
    """
    The resource tables that the report holds, as one dict per table.
    A table the project has no rows for is left out, so that a project
    with no volumes does not get an empty heading.
    """
    tables = []
    for title, key, columns in (('DNS zones', 'zones', ZONE_COLUMNS),
                                ('Volumes', 'volumes', VOLUME_COLUMNS),
                                ('Snapshots', 'snapshots', SNAPSHOT_COLUMNS),
                                ('Images', 'images', IMAGE_COLUMNS),
                                ('Instances', 'instances', INSTANCE_COLUMNS)):
        rows = report.get(key)
        if not rows:
            continue
        tables.append({
            'key': key,
            'title': title,
            'wide': len(columns) >= PDF_WIDE_COLUMNS,
            'columns': [{'label': name.capitalize(),
                         'class': pdf_cell_class(key, name, justify)}
                        for name, justify in columns],
            'rows': [[{'value': row.get(name, ''),
                       'class': pdf_cell_class(key, name, justify,
                                               row.get(name))}
                      for name, justify in columns]
                     for row in rows]})
    return tables

def pdf_cell_class(kind, name, justify, value=None):
    """
    The classes one cell of a listing carries: how it is set, and
    whether it holds quota while doing nothing, which is marked the
    way the terminal marks it.
    """
    parts = [justify, PDF_COLUMN_CLASS.get(name, '')]
    if name == 'status' and value in DORMANT_STATES.get(kind, ()):
        parts.append('warn')
    return ' '.join(part for part in parts if part)

def pdf_instances(telemetry):
    """
    What each instance used over the period, as a table of averages
    beside the charts of the project's totals.

    The columns are the charts, in their own units, so that a figure
    here can be held against the chart above it. The caption carries
    the averaging the terminal puts in its table title, which a pdf
    heading cannot: it is a line in the table of contents as well.
    """
    rows = telemetry.get('per_instance') or []
    columns = instance_columns(telemetry)
    if not rows or not columns:
        return None
    note, note_names = idle_note(telemetry)
    return {
        'columns': [{'label': 'Instance', 'class': ''},
                    {'label': 'Region', 'class': 'nowrap'}]
                   + [{'label': f'{title}{unit}', 'class': 'right nowrap'}
                      for title, _series, _scale, unit in columns],
        'rows': pdf_instance_rows(telemetry, rows, columns),
        'caption': instance_caption(columns, telemetry, averaged=True),
        'note': note,
        'note_names': note_names}

def pdf_instance_rows(telemetry, rows, columns):
    """
    The body of the per instance table: a row per instance, and under
    it a row for each disk it has besides the one it boots from.

    A disk row carries the device and its volume in the first cell,
    which the stylesheet indents and sets back by its class, and its
    figures only in the columns that are split by device.
    """
    body = []
    for row in rows:
        body.append([{'value': row['name'], 'class': ''},
                     {'value': row['region'], 'class': 'nowrap'}]
                    + [{'value': instance_figure(telemetry, row, series,
                                                 scale),
                        'class': 'right nowrap'}
                       for _title, series, scale, _unit in columns])
        for disk in row['disks']:
            body.append([{'value': disk['label'], 'class': 'sub'},
                         {'value': '', 'class': ''}]
                        + [{'value': figure, 'class': 'right nowrap'}
                           for figure in disk_figures(telemetry, row, disk,
                                                      columns)])
    return body

def pdf_charts(telemetry):
    """
    One entry per chart, with the plot already drawn and every figure
    already formatted. A chart of two series carries both under
    'series', and the template lays a figure line out for each.

    The scale, the ceiling and the summary clauses come from the same
    functions the terminal charts use, so the two renderings cannot
    drift apart in what they claim.
    """
    charts = []
    for group, title, specs in TELEMETRY_CHARTS:
        if group not in (telemetry.get('groups') or []):
            continue
        scale = chart_scale(telemetry, specs)
        found = [telemetry.get(key) or {} for _label, key, _style in specs]
        paired = len(specs) > 1
        if not any(one.get('collected') for one in found):
            charts.append({
                'group': group,
                'title': title, 'empty': 'no measures',
                'metric': ' or '.join(one.get('metric', key) for one, (
                    _l, key, _s) in zip(found, specs))})
            continue
        charts.append({
            'group': group,
            'title': title,
            # A pair names its metrics on its figure lines, one each.
            'metric': '' if paired else found[0]['metric'],
            'paired': paired,
            'svg': plot_svg(telemetry, specs, scale),
            'unit': scale['unit'],
            'top': format_value(scale['top']),
            'series': [pdf_series(telemetry, spec, scale, paired)
                       for spec in specs]})
    return charts

def pdf_series(telemetry, spec, scale, paired):
    """
    One series' figures under a chart. A series of a pair names its
    own metric, since the heading can only name one.
    """
    label, key, style = spec
    found = telemetry.get(key) or {}
    # Scaled before anything is computed from them, so that every
    # figure is in the unit on the axis. output_chart() divides in the
    # same place.
    values = [value / scale['divisor']
              for value in (found.get('values') or [])
              if value is not None]
    entry = {'label': label, 'colour': PLOT_COLOURS.get(style, '#333333'),
             'metric': found.get('metric', key) if paired else ''}
    if not values:
        entry['empty'] = f"no {found.get('metric', key)} measures"
        return entry
    average = sum(values) / len(values)
    entry.update({'low': format_value(min(values)),
                  'average': format_value(average),
                  'peak': format_value(max(values)),
                  'reporting': f"{found['reporting']} of "
                               f"{telemetry['instances']} instances",
                  'clauses': chart_clauses(telemetry, key, average)})
    return entry

def plot_svg(telemetry, specs, scale):
    """
    Draw a chart as an svg: one series filling up from the bottom, or
    two filling away from an axis across the middle.

    The svg carries no text: the axis labels are html around it, so
    that they are typeset with the rest of the document.
    """
    paired = len(specs) > 1
    base = PLOT_HEIGHT / 2 if paired else PLOT_HEIGHT
    parts = [f'<svg viewBox="0 0 {PLOT_WIDTH} {PLOT_HEIGHT}" '
             f'preserveAspectRatio="none" class="plot">']
    for index, spec in enumerate(specs):
        parts += plot_series(telemetry, spec, scale, base,
                             down=paired and index > 0)
    if paired:
        parts.append(f'<line x1="0" y1="{base}" x2="{PLOT_WIDTH}" '
                     f'y2="{base}" stroke="#999" stroke-width="0.8"/>')
    parts.append('</svg>')
    return ''.join(parts)

def plot_series(telemetry, spec, scale, base, down=False):
    """
    One series of a plot, and its ceiling if it has one, as svg parts.
    The series fills from y=base, away from it, over the pixels
    between base and the edge it grows towards.

    A gap in the data breaks the line rather than being drawn as zero,
    which is why each run of consecutive measures becomes a path of
    its own.
    """
    _label, key, style = spec
    series = telemetry.get(key) or {}
    values = series.get('values') or []
    top = scale['top'] or 1.0
    divisor = scale['divisor']
    span = PLOT_HEIGHT - base if down else base

    def point(index, value):
        count = max(len(values) - 1, 1)
        x = index / count * PLOT_WIDTH
        reach = min(value / divisor / top, 1.0) * span
        y = base + reach if down else base - reach
        return f'{x:.1f},{y:.1f}'

    colour = PLOT_COLOURS.get(style, '#333333')
    parts = []
    for run in runs_of(values):
        points = ' '.join(point(index, value) for index, value in run)
        first_x = point(run[0][0], 0.0).split(',')[0]
        last_x = point(run[-1][0], 0.0).split(',')[0]
        parts.append(f'<polygon points="{first_x},{base:g} {points} '
                     f'{last_x},{base:g}" fill="{colour}" '
                     f'fill-opacity="0.18"/>')
        parts.append(f'<polyline points="{points}" fill="none" '
                     f'stroke="{colour}" stroke-width="2"/>')
    # The ceiling is skipped where it is off the top of the axis, which
    # is what the terminal chart does rather than pinning it to the top
    # row and implying the use had reached it.
    ceiling = [value if value is None or value / divisor <= top else None
               for value in ceiling_values(telemetry, key)]
    for run in runs_of(ceiling):
        points = ' '.join(point(index, value) for index, value in run)
        parts.append(f'<polyline points="{points}" fill="none" '
                     f'stroke="{CEILING_COLOUR}" stroke-width="1.5" '
                     f'stroke-dasharray="6 4"/>')
    return parts

def runs_of(values):
    """
    Split a series into runs of consecutive measures, as lists of
    (index, value), dropping the gaps between them.
    """
    runs = []
    run = []
    for index, value in enumerate(values):
        if value is None:
            if len(run) > 1:
                runs.append(run)
            run = []
        else:
            run.append((index, value))
    if len(run) > 1:
        runs.append(run)
    return runs

#---------------------------------------------------------------------
# Helper functions
#---------------------------------------------------------------------
def in_parallel(jobs):
    """
    Run jobs and return their results as a list, in the order the jobs
    were given rather than the order they finished in.

    Each job is a callable taking no arguments. Everything run this way
    is an independent api request, and a request spends its time
    waiting for an answer with no python running, so threads shorten a
    round of them to about its slowest request. A job raising
    propagates out of here, as it would had the jobs been run one after
    the other, so a failed request abandons the report rather than
    printing it with a hole in it.
    """
    if len(jobs) < 2:
        return [job() for job in jobs]
    with ThreadPoolExecutor(max_workers=min(MAX_WORKERS, len(jobs))) as pool:
        # Submit every job before waiting for the first answer.
        futures = [pool.submit(job) for job in jobs]
        return [future.result() for future in futures]

def per_region(client, lister, *args):
    """
    Run one listing in every selected region at once, and return
    [(region, what it found)] in region order. The client the listing
    needs is built here, before the jobs start.
    """
    used = sorted(regions)
    prewarm(used, client)
    return list(zip(used, in_parallel([partial(lister, region, *args)
                                       for region in used])))

def prewarm(used, *factories):
    """
    Build the clients a round of parallel jobs is about to use, while
    nothing else is running.

    A client parses config.ini and sets up an authenticated session,
    and lru_cache does not keep two threads from doing that at the same
    time for the same region, so the jobs are handed clients that
    already exist instead of racing to build them.
    """
    for factory in factories:
        for region in used:
            factory(region)

@lru_cache(maxsize=None)
def designate_client():
    """The designate client. Designate is not region aware."""
    return himutils.get_client(Designate, options, logger)

@lru_cache(maxsize=None)
def cinder_client(region):
    """One cinder client per region, built on demand and reused."""
    return himutils.get_client(Cinder, options, logger, region)

@lru_cache(maxsize=None)
def glance_client(region):
    """One glance client per region, built on demand and reused."""
    return himutils.get_client(Glance, options, logger, region)

@lru_cache(maxsize=None)
def nova_client(region):
    """One nova client per region, built on demand and reused."""
    return himutils.get_client(Nova, options, logger, region)

@lru_cache(maxsize=None)
def gnocchi_client(region):
    """
    One gnocchi client per region, built on demand and reused, and
    given a timeout.

    The timeout is set here rather than in himlarcli because telemetry
    is the only thing that asks a region a question it cannot answer
    from its own side of the cloud: gnocchi is reached at the region's
    own metric api, which may not be open from the host the report
    runs on, where keystone and the rest are reached through one
    endpoint each. A keystoneauth session hands its timeout straight
    to requests, which reads a pair as (connect, read).
    """
    client = himutils.get_client(Gnocchi, options, logger, region)
    client.sess.timeout = TELEMETRY_TIMEOUT
    return client

@lru_cache(maxsize=None)
def project_instances(region, project_id):
    """
    The instances of one project in one region. Memoized because the
    counts, the instance table and the telemetry all need the same
    listing.
    """
    return nova_client(region).get_project_instances(project_id=project_id)

@lru_cache(maxsize=None)
def get_object(obj_type, obj_id):
    """
    Memoized keystone lookup by id. Many instances in a project share
    the same user, so the cache saves a round trip per instance.
    """
    return kc.get_by_id(obj_type, obj_id)

@lru_cache(maxsize=None)
def image_of(region, instance_image_id):
    """
    Return the (name, status) of an image by id, memoized because the
    instances of a project are usually built from a handful of images.
    """
    if not instance_image_id:
        return ('UNKNOWN', 'n/a')
    found = glance_client(region).find_image(filters={'id': instance_image_id},
                                            limit=1)
    if len(found) != 1:
        logger.debug(f'=> no image {instance_image_id} in region {region}')
        return ('UNKNOWN', 'n/a')
    return (found[0]['name'], found[0]['status'])

def image_id_of(instance):
    """
    Return the id of the image an instance was built from, or None. An
    instance booted from a volume has no image at all, and nova reports
    that as an empty string rather than as an empty dict.
    """
    if not isinstance(instance.image, dict):
        return None
    return instance.image.get('id')

def instance_addresses(instance):
    """
    Return the (ipv4, ipv6) addresses of an instance, as two lists.
    Both fixed and floating addresses are included, for every attached
    network.
    """
    ipv4 = []
    ipv6 = []
    for interfaces in instance.addresses.values():
        for interface in interfaces:
            if interface.get('version') == 4:
                ipv4.append(interface['addr'])
            elif interface.get('version') == 6:
                ipv6.append(interface['addr'])
    return ipv4, ipv6

def parse_timestamp(value, option):
    """
    Parse a --start or --end value as a UTC timestamp. A bare date is
    midnight UTC on that date.
    """
    if not value:
        return None
    for timeformat in ('%Y-%m-%d', '%Y-%m-%dT%H:%M', '%Y-%m-%dT%H:%M:%S',
                       '%Y-%m-%d %H:%M', '%Y-%m-%d %H:%M:%S'):
        try:
            return datetime.strptime(value, timeformat).replace(
                tzinfo=timezone.utc)
        except ValueError:
            continue
    himutils.fatal(f'{option} {value} is not a timestamp, use YYYY-MM-DD '
                   'or YYYY-MM-DDTHH:MM, in UTC')
    return None

def fmt_time(timestamp):
    """Format a period end for a header or an axis label."""
    return timestamp.strftime('%Y-%m-%d %H:%M')

def period_phrase(start, end):
    """
    A period in words, for the line under the title of the report.

    Said in days rather than to the minute: a headline is there to be
    taken in at a glance, and the telemetry section states the period
    exactly a page later. A period closing at a midnight ran to the
    day before it - a November report covers the 1st to the 30th, not
    to the 1st of December - and one cut off part way through a day
    ran to that day.
    """
    return day_span(start, end - timedelta(days=1) if on_midnight(end)
                    else end)

def on_midnight(timestamp):
    """Whether a timestamp falls on the opening of a day."""
    return (timestamp.hour, timestamp.minute) == (0, 0)

def day_span(first, last):
    """
    Two dates as one phrase, with each part said once: the month
    written once when both days fall in it, and the year once when
    both fall in the same year.
    """
    if first.date() == last.date():
        return long_date(last)
    if (first.year, first.month) == (last.year, last.month):
        return f'{first.day}{PERIOD_DASH}{long_date(last)}'
    if first.year == last.year:
        return (f'{first.day} {month_title(first)} '
                f'{PERIOD_DASH} {long_date(last)}')
    return f'{long_date(first)} {PERIOD_DASH} {long_date(last)}'

def long_date(timestamp):
    """A date as a reader says it: 30 November 2026."""
    return f'{timestamp.day} {month_title(timestamp)} {timestamp.year}'

def month_title(timestamp):
    """The name of the month, written for a headline."""
    return MONTH_NAMES[timestamp.month - 1].capitalize()

def short_date(timestamp):
    """
    Shorten a timestamp for display, so that 2022-02-16T11:35:27Z and
    2022-02-16T11:35:27.000000 both become 2022-02-16. Anything that
    does not look like a timestamp is passed through untouched.
    """
    if not isinstance(timestamp, str):
        return timestamp
    return re.sub(r'T\d\d:\d\d:\d\d(\.\d+)?Z?$', '', timestamp)

#=====================================================================
# Main program
#=====================================================================
# Run local function with the same name as the action (Note: - => _)
action = locals().get('action_' + options.action.replace('-', '_'))
if not action:
    himutils.fatal(f'function action_{options.action}() not implemented')
action()
