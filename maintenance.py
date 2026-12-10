#!/usr/bin/env python
"""
Maintenance campaign planner for compute hypervisors.

This tool plans instance migrations so hypervisors can be drained for
host-side maintenance: it picks a safe drain order (least-used HOST
first, so the heaviest drain happens when empty landing space is
largest) and assigns every instance a landing host via worst-fit
multi-way bin packing — each step's VMs migrate largest-first and
each lands on the most-free-RAM candidate among hosts this plan
will NOT drain later (settled hosts first, so VMs migrate once) —
respecting free RAM, free vCPU, free local DISK_GB where placement
tracks it (ceilings: (max_unit - reserved) x allocation_ratio, i.e.
overcommit AND the per-host reserved inventory included — nova
reports reserved_host_memory_mb [4096 on every osl
compute; bgo rtx6k 8192, dev stacks 512] and
reserved_host_cpus as placement 'reserved'), AND a free instance
slot: the scheduler's NumInstancesFilter admits a destination only
while num_instances < max_instances_per_host (hiera common: 150).

It only plans: it prints the ready-to-run per-host sequence
(./hypervisor.py disable, ./migrate.py instance <id> <target> --assume-yes
lines, a "# ready for maintenance" comment, ./hypervisor.py enable,
./maintenance.py mark). It performs no OpenStack changes of its own —
the only API use is read-only queries for servers, flavors, aggregates
and placement usage/inventories. The only file it ever writes is the
local state/maintenance.json, and only from the mark/unmark actions.

Run against live OpenStack (needs API access), or with --offline on any
machine: paste hypervisor.py/flavor outputs when prompted, flavor specs
come from the repo's config/flavors/.

Campaign resume: mark a host after it is maintained (mark / unmark,
local state/maintenance.json); re-running plan replans the remaining
hosts from current placement and prints the continued migrate.py
commands — copy-paste them into another terminal.
"""

import json
import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from himlarcli import tests
from himlarcli.parser import Parser
from himlarcli import utils as himutils

parser = Parser()
options = parser.parse_args()

# mark/unmark and --offline planning need no cloud access at all;
# plan needs them only for the live data path.
if getattr(options, 'offline', False) or options.action != 'plan':
    kc = None
    nc = None
    logger = None
else:
    # Only the live-cloud path needs the himlarcli venv; --help,
    # mark/unmark/clear and --offline planning run on any python that
    # can import himlarcli.
    tests.is_virtual_env()
    from himlarcli.keystone import Keystone
    from himlarcli.nova import Nova
    kc = Keystone(options.config, debug=options.debug)
    logger = kc.get_logger()
    nc = Nova(options.config, debug=options.debug, log=logger)



# ---------------------------------------------------------------------
# Offline planning: parse pasted live-himlarcli output (no cloud access)
# ---------------------------------------------------------------------
def read_block(prompt):
    print(f'\n>>> {prompt}')
    print('    paste now, finish with a blank line (Ctrl-D also works)')
    lines = []
    while True:
        try:
            line = input()
        except EOFError:
            break
        if not line.strip():
            break
        lines.append(line)
    return '\n'.join(lines)


def parse_hypervisor_table(text):
    """'./hypervisor.py list --format table -a <agg> -v' rows."""
    hosts = {}
    for line in text.splitlines():
        toks = line.split()
        if len(toks) < 10 or toks[0] == 'NAME':
            continue
        fits = re.findall(r'(\d+) / (\d+) \((\d+(?:\.\d+)?)\)', line)
        if len(fits) != 2:
            continue
        # columns: vCPUs then MEMORY (GiB), each "used / max (ratio)"
        v_used, v_max, v_ratio = (float(x) for x in fits[0])
        m_used, m_max, m_ratio = (float(x) for x in fits[1])
        name, state, status = toks[0], toks[-2].upper(), toks[-1].upper()
        aggregate = toks[1]
        # 'VMs' column == hypervisor running_vms == host_state.num_instances,
        # i.e. exactly what the scheduler's NumInstancesFilter checks.
        n_inst = int(toks[2]) if toks[2].isdigit() else None
        # NOTE: the hypervisor.py table shows max WITHOUT placement
        # 'reserved' (see get_resource_usage); offline plans are up to
        # reserved*ratio optimistic per host. Flag it once per paste.
        hosts[name] = {
            'short': name, 'fqdn': name, 'state': state, 'status': status,
            'cap_mb': m_max * m_ratio * 1024, 'used_mb': m_used * 1024,
            'cap_vcpu': v_max * v_ratio, 'used_vcpu': v_used,
            'cap_disk': None, 'used_disk': 0, 'n_inst': n_inst,
            'items': [], 'immovable': [], 'aggregate': aggregate,
        }
    if hosts:
        himutils.warning(
            'Offline table cannot show placement "reserved" inventory '
            '(nova reserves reserved_host_memory_mb [4096 on every osl '
            'compute] per '
            'host); free RAM below is up to reserved x ratio too '
            'optimistic — targets near full may refuse the migration.')
    return hosts


def load_flavor_specs():
    """Flavor specs from the repo checkout itself (config/flavors/*.yaml),
    nested as group -> name -> {vcpus, ram, disk}. No paste needed offline."""
    import glob
    import yaml
    flavors = {}
    pattern = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           'config', 'flavors', '*.yaml')
    for path in sorted(glob.glob(pattern)):
        try:
            data = yaml.safe_load(open(path))
        except Exception as exc:
            himutils.warning(f'Skipping flavor file {path}: {exc}')
            continue
        for entry in (data or {}).values():
            if not isinstance(entry, dict):
                continue
            for name, spec in entry.items():
                if isinstance(spec, dict) and 'ram' in spec:
                    flavors[name] = {'ram_mb': spec['ram'] or 0,
                                     'vcpus': spec.get('vcpus', 0) or 0,
                                     'disk_gb': spec.get('disk', 0) or 0}
    if not flavors:
        himutils.fatal(f'No flavor specs found under {pattern}')
    return flavors


def parse_instances(text):
    """'./hypervisor.py instances <host> --format csv':
    uuid,name,STATE,flavor rows plus a final total,active,shutoff count line."""
    rows, counts = [], None
    uuid_re = re.compile(r'^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$')
    for line in text.splitlines():
        parts = [p.strip() for p in line.strip().split(',')]
        if len(parts) == 4 and uuid_re.match(parts[0]):
            rows.append({'id': parts[0], 'name': parts[1],
                         'state': parts[2].upper(), 'flavor': parts[3]})
        elif len(parts) == 3 and all(p.isdigit() for p in parts):
            counts = tuple(int(p) for p in parts)
    if counts and counts[0] != len(rows):
        himutils.warning(f'Pasted instance count {counts[0]} != '
                         f'{len(rows)} parsed rows (active {counts[1]}, '
                         f'shutoff {counts[2]}) — possible truncation')
    return rows


def collect_hosts_offline(scope, to_patch, prefetched_table_hosts=None):
    hosts = prefetched_table_hosts or parse_hypervisor_table(read_block(
        './hypervisor.py list --format table -a <aggregate> -v'))
    if not hosts:
        himutils.fatal('No host rows found in pasted table')
    flavors = load_flavor_specs()
    print(f'(flavor specs loaded from repo config/flavors: {len(flavors)} flavors)')
    lumped = []
    done_pasting = False
    for short in sorted(to_patch):
        if short not in hosts:
            himutils.warning(f'{short}: not present in pasted table')
            continue
        if hosts[short]['status'] != 'ENABLED':
            continue  # disabled spares are landing space, never prompted
        rows = None
        if not done_pasting:
            text = read_block(
                f'./hypervisor.py instances {short} --format csv'
                '   (empty/blank line = no more pastes; the rest are'
                ' planned as whole-host lumps)')
            if text.strip():
                rows = parse_instances(text)
            else:
                done_pasting = True
        if rows is None:
            # No instance list: plan the host's used totals as one lump.
            # Conservative: one lump is harder to place than the real VMs,
            # so a feasible plan stays feasible.
            lumped.append(short)
            hosts[short]['items'] = [{
                'id': None, 'name': f'<bulk {short}>',
                'ram_mb': int(hosts[short]['used_mb']),
                'vcpus': int(hosts[short]['used_vcpu']), 'disk_gb': 0,
                'flavor': 'lump (no list pasted)'}]
            continue
        items, immovable = [], []
        for r in rows:
            f = flavors.get(r['flavor'])
            if not f:
                himutils.warning(f'Unknown flavor {r["flavor"]} for {r["name"]}, '
                                 f'counting as 0 MB')
                f = {'ram_mb': 0, 'vcpus': 0, 'disk_gb': 0}
            item = {'id': r['id'], 'name': r['name'],
                    'ram_mb': f['ram_mb'],
                    'vcpus': f['vcpus'], 'disk_gb': f['disk_gb'],
                    'flavor': r['flavor']}
            if r['state'] in ('ACTIVE', 'SHUTOFF', 'PAUSED'):
                items.append(item)
            else:
                item['state'] = r['state']
                immovable.append(item)
        hosts[short]['items'] = items
        hosts[short]['immovable'] = immovable
    if lumped:
        himutils.warning(f"{len(lumped)} host(s) without instance lists are "
                         'planned as single whole-host lumps (their table '
                         'totals): ' + ', '.join(lumped))
    return hosts


def resolve_scope_offline(hosts):
    """Scope = table rows belonging to the -a aggregate, narrowed by
    positional host names if given."""
    scope = {h['short'] for h in hosts.values()
             if h.get('aggregate') == options.aggregate}
    if not scope:
        himutils.fatal(f"No rows in pasted table belong to aggregate "
                       f"'{options.aggregate}'")
    if options.source:
        unknown = sorted(set(options.source) - scope)
        if unknown:
            himutils.fatal(f'{unknown} not in aggregate {options.aggregate}')
        scope &= set(options.source)
    return scope


# ---------------------------------------------------------------------
# Maintenance state: which hosts are already serviced this campaign.
# Local file so re-runs from any session on this proxy resume correctly.
# ---------------------------------------------------------------------
# Scheduler hard limit on VMs per host (hieradata common/modules/nova.yaml:
# nova::scheduler::filter::max_instances_per_host). NumInstancesFilter
# admits a destination only while num_instances < this value. Override
# per cloud in config.ini: [openstack] max_instances_per_host = ...
MAX_INSTANCES_PER_HOST = 150

STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          'state', 'maintenance.json')


def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def save_state(state):
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    tmp = STATE_FILE + '.tmp'
    with open(tmp, 'w') as f:
        json.dump(state, f, indent=1, sort_keys=True)
    os.replace(tmp, STATE_FILE)


def mark_host(short, note='maintained'):
    state = load_state()
    state[short] = {'marked': time.strftime('%Y-%m-%dT%H:%M:%S'), 'note': note}
    save_state(state)
    himutils.info(f'{short} marked as maintained ({STATE_FILE})')


def action_mark():
    for short in options.source:
        mark_host(short)


def action_clear():
    save_state({})
    himutils.info('Maintenance state cleared: no hosts marked. '
                  'Next plan starts a fresh campaign.')


def action_unmark():
    state = load_state()
    for short in options.source:
        if state.pop(short, None) is not None:
            himutils.info(f'{short} unmarked')
        else:
            himutils.warning(f'{short} was not marked')
    save_state(state)


def resolve_scope():
    """Scope = all hosts of the -a aggregate, optionally narrowed by
    positional host names. Returns (short_names, aggregate_names)."""
    aggs = {a.name: a.hosts for a in nc.get_aggregates(False)}
    if options.aggregate not in aggs:
        himutils.fatal(f"Aggregate '{options.aggregate}' not found. "
                       'Specify one with -a, e.g.: plan -a central1 '
                       '[host ...]')
    scope = {re.sub(r'\.mgmt\..+?\.uhdc\.no$', '', fqdn)
             for fqdn in aggs[options.aggregate]}
    if options.source:
        unknown = sorted(set(options.source) - scope)
        if unknown:
            himutils.fatal(f'{unknown} not in aggregate {options.aggregate}')
        scope &= set(options.source)
    return scope, {options.aggregate}


# ---------------------------------------------------------------------
# Dry-run planning: predict drain order + migration paths (read-only)
# ---------------------------------------------------------------------
def get_resource_usage(placement, hypervisor_uuid):
    """Same helper as hypervisor.py: per-host usage/inventory from placement."""
    usages = placement.get_resource_provider_usages(hypervisor_uuid).get('usages', {})
    inventories = placement.get_resource_provider_inventories(hypervisor_uuid)
    cpu_class = 'VCPU' if 'VCPU' in usages else 'PCPU'
    inv_cpu = inventories.get(cpu_class, {})
    inv_mem = inventories.get('MEMORY_MB', {})
    inv_disk = inventories.get('DISK_GB', {})
    # Placement enforces: allocations + new <= (total - reserved) *
    # allocation_ratio. nova-compute reports reserved_host_cpus as
    # VCPU 'reserved' and reserved_host_memory_mb as MEMORY_MB
    # 'reserved' (himlar hiera: 4096 MB on every osl compute;
    # bgo rtx6k 8192, dev stacks 512; reserved_host_cpus unset = 0),
    # so 'reserved'
    # must be subtracted from the ceiling or plans come out ~
    # reserved*ratio too optimistic per host and placement rejects
    # the migration (PlacementAllocationExceeded) at execution time.
    return {
        'vcpu_used': usages.get(cpu_class, 0),
        'vcpu_max': inv_cpu.get('max_unit', 0),
        'vcpu_ratio': inv_cpu.get('allocation_ratio', 1),
        'vcpu_reserved': inv_cpu.get('reserved', 0),
        'mem_used': usages.get('MEMORY_MB', 0),
        'mem_max': inv_mem.get('max_unit', 0),
        'mem_ratio': inv_mem.get('allocation_ratio', 1),
        'mem_reserved': inv_mem.get('reserved', 0),
        'disk_used': usages.get('DISK_GB', 0),
        'disk_max': inv_disk.get('max_unit', 0),
        'disk_ratio': inv_disk.get('allocation_ratio', 1),
        'disk_reserved': inv_disk.get('reserved', 0),
    }


def gather_context():
    """One-time live-path context: Placement client, flavor spec map,
    project names. Built once per plan run, not per aggregate."""
    region = kc.get_config('openstack', 'region')
    from himlarcli.placement import Placement
    placement = Placement(kc, region)

    # One call for all flavor specs (source of truth: the API, which
    # flavor.py maintains from config/flavors/*.yaml). Keyed by id and name.
    flavor_specs = {}
    for fl in nc.get_flavors():
        spec = {'ram_mb': getattr(fl, 'ram', 0) or 0,
                'vcpus': getattr(fl, 'vcpus', 0) or 0,
                'disk_gb': getattr(fl, 'disk', 0) or 0}
        flavor_specs[str(fl.id)] = spec
        flavor_specs[fl.name] = spec

    # Project id -> name for the per-instance comments (one call; the
    # offline path has no project column and simply omits it).
    project_names = {p.id: p.name for p in kc.get_all_projects()}
    return placement, flavor_specs, project_names


def collect_hosts(aggregate, to_patch, ctx, max_inst=MAX_INSTANCES_PER_HOST):
    """
    Gather hosts of an aggregate with placement usage (concurrently,
    same pattern as hypervisor.py list -v). The per-host instance lists
    are only fetched for the hosts being drained (to_patch): the
    capacity ledger comes from placement alone, so a campaign resume
    (one or two hosts left to drain) re-plans with 2 placement calls
    per host instead of a full instance list for every host. Side
    effect: the un-migratable-instance notes only cover drain targets.
    Returns {short_name: host-dict}.
    """
    placement, flavor_specs, project_names = ctx

    def flavor_of(instance):
        fl = instance.flavor if isinstance(instance.flavor, dict) else {}
        f = flavor_specs.get(str(fl.get('id', ''))) or \
            flavor_specs.get(fl.get('original_name', ''))
        if not f and 'ram' in fl:
            # Some nova-client versions return the flavor expanded inline
            # (ram/vcpus/disk, no id) — migrate.py relies on that shape.
            f = {'ram_mb': fl.get('ram') or 0,
                 'vcpus': fl.get('vcpus') or 0,
                 'disk_gb': fl.get('disk') or 0}
        if not f:
            himutils.warning(f'Unknown flavor {instance.flavor} for '
                             f'{instance.name}, counting as 0 MB')
            f = {'ram_mb': 0, 'vcpus': 0, 'disk_gb': 0}
        return f

    timed = {'placement': 0.0, 'nova': 0.0, 'nova_calls': 0}
    timed_lock = threading.Lock()

    def gather(host):
        t0 = time.perf_counter()
        usage = get_resource_usage(placement, host.id)
        t1 = time.perf_counter()
        instances = []
        if re.sub(r'\.mgmt\..+?\.uhdc\.no$', '',
                  host.hypervisor_hostname) in to_patch:
            instances = nc.get_all_instances(search_opts={
                'all_tenants': 1, 'host': host.hypervisor_hostname})
            t2 = time.perf_counter()
            with timed_lock:
                timed['placement'] += t1 - t0
                timed['nova'] += t2 - t1
                timed['nova_calls'] += 1
        else:
            # capacity comes from placement alone
            with timed_lock:
                timed['placement'] += t1 - t0
        return host, usage, instances

    # Instance COUNTS for every host come from one hypervisor-detail
    # call: running_vms is the exact number the scheduler's
    # NumInstancesFilter compares against max_instances_per_host
    # (num_instances < max). It can be slow on a large cell (reads
    # every compute node), so it runs INSIDE the gather pool, overlapped
    # with the per-host placement calls, instead of serializing first.
    def hv_detail():
        t0 = time.perf_counter()
        hvs = nc.get_hosts(detailed=True)
        return hvs, time.perf_counter() - t0
    # max_inst falsy (config.ini max_instances_per_host = 0): instance
    # counts (and this endpoint, the likeliest slow call) are skipped.

    hosts = {}
    t0 = time.perf_counter()
    host_objs = nc.get_aggregate_hosts(aggregate=aggregate, detailed=False)
    t_agg = time.perf_counter() - t0
    with ThreadPoolExecutor(max_workers=10) as executor:
        hv_future = executor.submit(hv_detail) if max_inst else None
        t0 = time.perf_counter()
        results = list(executor.map(gather, host_objs))
        t_gather = time.perf_counter() - t0
        hvs, t_hv = hv_future.result() if hv_future else ([], 0.0)

    n_inst_by_host = {}
    for hv in hvs:
        hn = getattr(hv, 'hypervisor_hostname', None) or \
             getattr(getattr(hv, 'service', None), 'host', None)
        if hn:
            n_inst_by_host[hn] = getattr(hv, 'running_vms', None)

    himutils.info(
        f'Live gather: aggregate-hosts {t_agg:.1f}s, hypervisor-detail '
        f'{t_hv:.1f}s (overlapped), per-host calls {t_gather:.1f}s wall '
        f'(placement {2 * len(host_objs)} calls {timed["placement"]:.1f}s, '
        f'nova-list {timed["nova_calls"]} calls {timed["nova"]:.1f}s; '
        f'sums, running 10-wide)')

    for host, usage, instances in results:
            fqdn = host.hypervisor_hostname
            short = re.sub(r'\.mgmt\..+?\.uhdc\.no$', '', fqdn)
            items, immovable = [], []
            for inst in instances:
                f = flavor_of(inst)
                fl = inst.flavor if isinstance(inst.flavor, dict) else {}
                item = {'id': inst.id, 'name': inst.name,
                        'ram_mb': f['ram_mb'],
                        'vcpus': f['vcpus'], 'disk_gb': f['disk_gb'],
                        'flavor': fl.get('original_name')
                                  or f"id {fl.get('id', '?')}",
                        'project': project_names.get(
                            getattr(inst, 'tenant_id', None), '?')}
                state = getattr(inst, 'OS-EXT-STS:vm_state')
                if state in ('active', 'paused', 'stopped'):
                    items.append(item)
                else:
                    item['state'] = state
                    immovable.append(item)
            hosts[short] = {
                'short': short, 'fqdn': fqdn,
                'state': host.state.upper(), 'status': host.status.upper(),
                'n_inst': n_inst_by_host.get(fqdn, n_inst_by_host.get(short)),
                'cap_mb': ((usage['mem_max'] - usage['mem_reserved'])
                           * usage['mem_ratio']),
                'used_mb': usage['mem_used'],
                'cap_vcpu': ((usage['vcpu_max'] - usage['vcpu_reserved'])
                             * usage['vcpu_ratio']),
                'used_vcpu': usage['vcpu_used'],
                'cap_disk': (((usage['disk_max'] - usage['disk_reserved'])
                              * usage['disk_ratio'])
                             if usage['disk_max'] else None),
                'used_disk': usage['disk_used'],
                'items': items, 'immovable': immovable,
            }
    return hosts


def build_plan(hosts, to_patch, scope_label,
               fix_label='manual SSH or ansible', maintained=None,
               batch=False, max_inst=MAX_INSTANCES_PER_HOST):
    # Returns steps: [{'short': host, 'assign': {target: [item]}, 'unplaced': [item]}]
    # maintained: hosts already serviced this campaign (skipped, landing space)
    """
    hosts: {short: {short, fqdn, state, status, cap_mb, used_mb, cap_vcpu,
                    used_vcpu, items[{name,ram_mb,vcpus}], immovable}}
    to_patch: set of short names to drain (others only landing space).
    Prints the plan; no OpenStack calls: testable offline.

    Order: drain hosts by ascending used RAM. Aggregate feasibility is
    order independent (draining i needs c_i + U <= C regardless of prior
    steps; drained hosts return empty and only add space), so the order
    only manages fragmentation risk for indivisible VMs.
    Assignment: decreasing-items worst-fit bin packing with a
    settle-once preference: targets are split into settled hosts (not
    drained by any later step — untouched or already emptied) and
    future drain hosts; settled hosts are preferred, and worst-fit
    (most remaining free RAM) applies within each tier. This keeps VMs
    from landing on a host that a later step drains and having to
    migrate again, and it naturally uses empty maintained hosts.
    Every placement must fit free RAM and free vCPU, plus free DISK_GB
    where the host has a placement DISK_GB inventory (local-disk
    aggregates); ceilings = placement (max_unit - reserved) x
    allocation_ratio, i.e. overcommit and reserved inventory included.
    A host must ALSO have a free instance slot: the scheduler's
    NumInstancesFilter admits a destination only while
    num_instances < max_instances_per_host (hiera common: 150), so a
    host sitting at exactly the cap cannot receive anything however
    empty it looks in RAM/vCPU. Hosts without DISK_GB inventory (central disk)
    have no disk constraint.
    """
    up = [h for h in hosts.values() if h['state'] == 'UP']
    drain = [h for h in up if h['status'] == 'ENABLED' and h['short'] in to_patch]
    spares = [h for h in up if h['status'] == 'DISABLED']
    down = [h for h in hosts.values() if h['state'] != 'UP']
    total_c = sum(h['cap_mb'] for h in up) / 1024
    total_u = sum(h['used_mb'] for h in up) / 1024
    free = {s: h['cap_mb'] - h['used_mb'] for s, h in hosts.items()
            if h['state'] == 'UP'}
    free_vcpu = {s: h['cap_vcpu'] - h['used_vcpu'] for s, h in hosts.items()
                 if h['state'] == 'UP'}
    # Disk is a third constraint only on hosts/aggregates with local disk
    # (placement DISK_GB inventory); None = not tracked, constraint off.
    free_disk = {s: h['cap_disk'] - h['used_disk'] for s, h in hosts.items()
                 if h['state'] == 'UP' and h.get('cap_disk')}
    # NumInstancesFilter ledger: remaining VM slots per host (None =
    # instance count unknown, constraint off for that host).
    inst_left = {s: (max_inst - h['n_inst'])
                 if (max_inst and h.get('n_inst') is not None)
                 else None for s, h in hosts.items() if h['state'] == 'UP'}

    for short in to_patch:
        if short not in hosts:
            print(f'WARNING: {short} not found in {scope_label}')
    print(f'Scope {scope_label}: {len(up)} up ({len(drain)} to drain, '
          f'{len(spares)} disabled spare, {len(down)} down)')
    total_cv = sum(h['cap_vcpu'] for h in up)
    total_uv = sum(h['used_vcpu'] for h in up)
    print(f'Cluster RAM: {total_u:.0f} GB used of {total_c:.0f} GB '
          f'(headroom {total_c - total_u:.0f} GB)')
    print(f'Cluster vCPU: {total_uv:.0f} used of {total_cv:.0f} '
          f'(overcommitted ceiling) (headroom {total_cv - total_uv:.0f})')
    if free_disk:
        cd = sum(h['cap_disk'] for h in up if h.get('cap_disk'))
        ud = sum(h['used_disk'] for h in up if h.get('cap_disk'))
        print(f'Cluster DISK (local-disk hosts only): {ud:.0f} GB used of '
              f'{cd:.0f} GB (headroom {cd - ud:.0f} GB)')
    for h in down:
        print(f'NOTE: {h["short"]} is DOWN: capacity not counted')
    for h in up:
        if max_inst and h.get('n_inst') is not None \
                and h['n_inst'] >= max_inst:
            print(f'NOTE: {h["short"]} holds {h["n_inst"]} VMs, at the '
                  f'scheduler cap max_instances_per_host ({max_inst}): it '
                  f'cannot receive migrations (NumInstancesFilter)')
    for h in spares:
        if h['used_mb'] > 0:
            print(f'WARNING: {h["short"]} is DISABLED but still holds '
                  f'{h["used_mb"]/1024:.0f} GB — disabled hosts are landing '
                  f'space only and are never drained. Enable it to include '
                  f'it in the plan, or drain it manually.')
    for h in hosts.values():
        if h['immovable']:
            print(f'NOTE: {h["short"]} has un-migratable instances: '
                  + ', '.join(f'{i["name"]} [{i["state"]}]'
                              for i in h['immovable'])
                  + ' — clean these up before draining this host')

    # Aggregate feasibility per resource (c_i + U <= C, order independent)
    for h in drain:
        if h['cap_mb'] / 1024 + total_u > total_c:
            print(f'WARNING: {h["short"]}: own capacity ({h["cap_mb"]/1024:.0f} GB) '
                  f'+ cluster use ({total_u:.0f} GB) exceeds total capacity '
                  f'({total_c:.0f} GB) — cannot drain alone')
        if h['cap_vcpu'] + total_uv > total_cv:
            print(f'WARNING: {h["short"]}: own vcpu capacity ({h["cap_vcpu"]:.0f}) '
                  f'+ cluster use ({total_uv:.0f}) exceeds total vcpu capacity '
                  f'({total_cv:.0f}) — cannot drain alone')
    if free_disk:
        cd = sum(h['cap_disk'] for h in up if h.get('cap_disk'))
        ud = sum(h['used_disk'] for h in up if h.get('cap_disk'))
        for h in drain:
            if not h.get('cap_disk'):
                continue
            if h['cap_disk'] + ud > cd:
                print(f'WARNING: {h["short"]}: own disk capacity ({h["cap_disk"]:.0f} GB) '
                      f'+ cluster disk use ({ud:.0f} GB) exceeds total disk capacity '
                      f'({cd:.0f} GB) — cannot drain its local-disk VMs alone')

    # Drain smallest-used first; worst-fit: biggest VM first onto the target
    # with the most free RAM
    order = sorted(drain, key=lambda h: h['used_mb'])
    if maintained:
        print('Maintained and skipped (replanned from live state): '
              + ', '.join(sorted(maintained)))
    print('\nDrain order (ascending used RAM): '
          + ', '.join(h['short'].replace('osl-compute-', '') for h in order)
          + '\n')

    failed, steps = [], []
    for step, h in enumerate(order, 1):
        unplaced = []
        assign = {}
        # VMs should settle once: prefer targets that this plan will
        # NOT drain in a later step (settled hosts — untouched ones and
        # ones already emptied by an earlier step). Landing a VM on a
        # future drain host means migrating it a second time; settled
        # hosts (e.g. empty already-maintained ones) only lose worst-fit
        # priority when their capacity genuinely cannot absorb the VM.
        future = {f['short'] for f in order[step:]}
        for item in sorted(h['items'], key=lambda x: -x['ram_mb']):
            placed = False
            for t in sorted(free, key=lambda n: (n in future, -free[n])):
                if (t == h['short'] or free[t] < item['ram_mb']
                        or free_vcpu[t] < item['vcpus']
                        or (t in free_disk
                            and free_disk[t] < item.get('disk_gb', 0))
                        or (inst_left.get(t) is not None
                            and inst_left[t] <= 0)):
                    continue
                free[t] -= item['ram_mb']
                free_vcpu[t] -= item['vcpus']
                if t in free_disk:
                    free_disk[t] -= item.get('disk_gb', 0)
                if inst_left.get(t) is not None:
                    inst_left[t] -= 1
                assign.setdefault(t, []).append(item)
                placed = True
                break
            if not placed:
                unplaced.append(item)
        used_gb = sum(i['ram_mb'] for i in h['items']) / 1024
        print(f'# Step {step:2d}: drain {h["short"]} '
              f'({len(h["items"])} VMs, {used_gb:.0f} GB)')
        print(f'./hypervisor.py disable {h["short"]}   '
              f'# first: stop new scheduling')
        print('# run these migrations (e.g. in another terminal):')
        for t, moved in assign.items():
            if batch:
                ids = [i['id'] for i in moved if i.get('id')]
                if ids:
                    print(f'./migrate.py instance ' + ' '.join(ids) +
                          f' {t} --assume-yes   # {len(ids)} VM(s)')
            for i in moved:
                if not i.get('id'):
                    print(f'# lump, no list pasted: '
                          f'./migrate.py drain {h["short"]} --assume-yes  '
                          f'# {i["ram_mb"]/1024:.0f} GB')
                elif not batch:
                    proj = f'  ({i["project"]})' if i.get('project') else ''
                    print(f'./migrate.py instance {i["id"]} {t} --assume-yes   '
                          f'# {i["name"]}{proj}  {i.get("flavor", "?")}  '
                          f'{i["vcpus"]} vCPU  {i["ram_mb"]/1024:.0f} GB')

        if unplaced:
            print(f'    !! no fit for: '
                  + ', '.join(f'{i["name"]} ({i["ram_mb"]/1024:.0f} GB)'
                              for i in unplaced))
            failed.append(h['short'])
        print(f'# >>> {h["short"]} is now EMPTY and DISABLED: ready for '
              f'maintenance ({fix_label})')
        print(f'# >>> once maintenance is done and nova-compute is back up:')
        print(f'./hypervisor.py enable {h["short"]}')
        print(f'./maintenance.py mark {h["short"]}   '
              f'# next plan run will resume past this host')
        # host returns after fix, empty
        free[h['short']] = h['cap_mb']
        free_vcpu[h['short']] = h['cap_vcpu']
        if h['short'] in free_disk:
            free_disk[h['short']] = h['cap_disk']
        steps.append({'short': h['short'], 'assign': assign,
                      'unplaced': unplaced})

    print('-----')
    print('Plan feasible: '
          + (f'NO, steps for: {", ".join(failed)}' if failed else 'yes, all steps'))
    return steps


# ---------------------------------------------------------------------
# Main action
# ---------------------------------------------------------------------
def action_plan():
    if not options.aggregate:
        himutils.fatal('Specify an aggregate with -a, e.g.: '
                       'plan -a central1 [host ...]')
    if getattr(options, 'offline', False):
        hosts_pre = parse_hypervisor_table(read_block(
            f'./hypervisor.py list --format table -a {options.aggregate} -v'))
        scope = resolve_scope_offline(hosts_pre)
        agg_label = options.aggregate
    else:
        scope, agg_names = resolve_scope()
        agg_label = ','.join(sorted(agg_names))

    state = load_state()
    maintained = {s_ for s_ in scope if s_ in state}
    remaining = scope - maintained
    if maintained:
        himutils.info(f'Resuming: {len(maintained)} host(s) already marked as '
                      f'maintained, planning the remaining {len(remaining)}')
    if not remaining:
        himutils.info('All hosts in scope are marked maintained. '
                      'Use unmark to redo one.')
        return

    if getattr(options, 'offline', False):
        hosts = collect_hosts_offline(scope, remaining,
                                      prefetched_table_hosts=hosts_pre)
    else:
        ctx = gather_context()
        hosts = {}
        max_inst = MAX_INSTANCES_PER_HOST
        cfgv = nc.get_config('openstack', 'max_instances_per_host')
        if cfgv is not None:
            max_inst = int(cfgv)
        for aggregate in sorted(agg_names):
            hosts.update(collect_hosts(aggregate, remaining, ctx,
                                       max_inst))
    fix_label = 'maintenance by operator — ssh/ansible/console'
    max_inst = MAX_INSTANCES_PER_HOST
    if not getattr(options, 'offline', False):
        cfgv = nc.get_config('openstack', 'max_instances_per_host')
        if cfgv is not None:
            max_inst = int(cfgv)   # 0 disables the constraint + the call
    build_plan(hosts, remaining, agg_label, fix_label, maintained,
               options.batch, max_inst)


# Run local function with the same name as the action
action = locals().get('action_' + options.action)
if not action:
    himutils.fatal("Function action_%s() not implemented" % options.action)
try:
    action()
except BrokenPipeError:
    pass
finally:
    # Output piped to less/head and the reader quit early: the failed
    # write usually surfaces only at the shutdown flush (exit code 120
    # plus an "Exception ignored" traceback). Flush here instead, and on
    # EPIPE point stdout at /dev/null so the shutdown flush is silent.
    try:
        sys.stdout.flush()
    except BrokenPipeError:
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, sys.stdout.fileno())
