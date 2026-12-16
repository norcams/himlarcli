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
local state/maintenance.json (mark/unmark/clear actions, and the lane
groups of plan --parallel).

Run against live OpenStack (needs API access).

Campaign resume: mark a host after it is maintained (mark / unmark,
local state/maintenance.json); re-running plan replans the remaining
hosts from current placement and prints the continued migrate.py
commands — copy-paste them into another terminal. With --parallel,
each lane can be re-planned on its own (plan -a AGG <that lane's
hosts>): the stored lane groups keep the other lanes' unfinished
hosts out of both drain and landing.

DISABLED hosts are never landing space (nor drained): a host an
older, still-running plan has disabled stays untouched by a re-run
until that plan finishes maintenance and re-enables + marks it.
This makes it safe to plan AND execute a second pass while a first
plan is still in flight.
"""

import json
import os
import shlex
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from himlarcli import tests
from himlarcli.parser import Parser
from himlarcli import utils as himutils

parser = Parser()
options = parser.parse_args()

# mark/unmark/clear need no cloud access at all; only plan does.
if options.action != 'plan':
    kc = None
    nc = None
    logger = None
else:
    # Only the live-cloud path needs the himlarcli venv; --help and
    # mark/unmark/clear run on any python that can import himlarcli.
    tests.is_virtual_env()
    from himlarcli.keystone import Keystone
    from himlarcli.nova import Nova
    kc = Keystone(options.config, debug=options.debug)
    logger = kc.get_logger()
    nc = Nova(options.config, debug=options.debug, log=logger)



# ---------------------------------------------------------------------
# Maintenance state: which hosts are already serviced this campaign.
# Local file so re-runs from any session on this proxy resume correctly.
# ---------------------------------------------------------------------
# Scheduler hard limit on VMs per host (hieradata common/modules/nova.yaml:
# nova::scheduler::filter::max_instances_per_host). NumInstancesFilter
# admits a destination only while num_instances < this value. Override
# per cloud in config.ini: [openstack] max_instances_per_host = ...
MAX_INSTANCES_PER_HOST = 150


def short_name(fqdn):
    """Host short name: first label of the FQDN. Generic across
    domains (hypervisor hostnames are currently <name>.mgmt.<region>
    .uhdc.no, but do not hardcode the suffix)."""
    return fqdn.split('.')[0]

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
    scope = {short_name(fqdn) for fqdn in aggs[options.aggregate]}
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

    # Project id -> name for the per-instance comments (one call).
    project_names = {p.id: p.name for p in kc.get_all_projects()}
    return placement, flavor_specs, project_names


def collect_hosts(aggregate, to_patch, ctx, max_inst=MAX_INSTANCES_PER_HOST):
    """
    Gather hosts of an aggregate with placement usage (concurrently,
    same pattern as hypervisor.py list -v). One host-filtered instance
    list per UP host: drain targets need the items, every other UP
    host needs its DB VM count for the instance-slot ledger — the
    novaclient hypervisor view here carries no running_vms at all, and
    a whole-cell count sweep is too slow. Down hosts skip the call.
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
        if host.state != 'down':
            # One host-filtered server list per UP host. Drain targets
            # need the instance items; every other UP host needs the
            # COUNT: the slot ledger (NumInstancesFilter vs
            # max_instances_per_host) is modelled from the DB count —
            # this python-novaclient's hypervisor view carries NO
            # running_vms field at all (verified 2026-12-11 on
            # bgo-proxy-01: all 124 hypervisor objects lack usage
            # fields), and a whole-cell fallback sweep is too slow.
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

    hosts = {}
    t0 = time.perf_counter()
    host_objs = nc.get_aggregate_hosts(aggregate=aggregate, detailed=False)
    t_agg = time.perf_counter() - t0
    with ThreadPoolExecutor(max_workers=10) as executor:
        t0 = time.perf_counter()
        results = list(executor.map(gather, host_objs))
        t_gather = time.perf_counter() - t0

    himutils.info(
        f'Live gather: aggregate-hosts {t_agg:.1f}s, per-host calls '
        f'{t_gather:.1f}s wall (placement {2 * len(host_objs)} calls '
        f'{timed["placement"]:.1f}s, nova-list {timed["nova_calls"]} calls '
        f'{timed["nova"]:.1f}s; sums, running 10-wide)')

    for host, usage, instances in results:
            fqdn = host.hypervisor_hostname
            short = short_name(fqdn)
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
            # Slot ledger source: DB count of assigned instances, same
            # counting rule as the scheduler's Stats counter (counts
            # shutoff/paused, excludes shelved_offloaded).
            n_inst = None
            if host.state != 'down':
                n_inst = sum(
                    1 for inst in instances
                    if getattr(inst, 'OS-EXT-STS:vm_state',
                               '') != 'shelved_offloaded')
            hosts[short] = {
                'short': short, 'fqdn': fqdn,
                'state': host.state.upper(), 'status': host.status.upper(),
                'n_inst': n_inst,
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


def pending_other_lanes(lanes_map, maintained, mine):
    """Stored lane-group hosts this run must keep out of drain AND
    landing: hosts that are neither marked done nor part of the
    current host set (mine) are still being worked by another lane.
    IMPORTANT: deliberately NOT filtered by the (lane-narrowed) scope
    — the other lanes' hosts are precisely the ones missing from a
    lane-scoped run's scope."""
    if not mine:
        return set()
    return {s_ for grp in lanes_map.values()
            for s_ in grp if s_ not in maintained and s_ not in mine}


def update_lane_state(agg_label, new_groups):
    """Store (new_groups truthy) or drop the stored lane groups of one
    aggregate. Only full-scope plan runs call this; lane-scoped re-runs
    only read the state. State is re-read immediately before writing so
    marks written by a concurrent lane terminal are never lost:
    planner-side writes touch ONLY the '_lanes' key — only
    clear/unmark touch marks. Returns True if anything was written."""
    st = load_state()
    if new_groups:
        st.setdefault('_lanes', {})[agg_label] = new_groups
    elif isinstance(st.get('_lanes'), dict) and agg_label in st['_lanes']:
        st['_lanes'].pop(agg_label)
        if not st['_lanes']:
            del st['_lanes']
    else:
        return False
    save_state(st)
    return True


def build_plan(hosts, to_patch, scope_label,
               fix_label='manual SSH or ansible', maintained=None,
               batch=False, max_inst=MAX_INSTANCES_PER_HOST,
               sensitive=None, parallel=1, lane_out=None,
               exclude=(), lane_record=None, replan_opts=''):
    # Returns steps: [{'short': host, 'assign': {target: [item]}, 'unplaced':
    # [item], 'lines': [...], 'used_gb': GB}]
    # maintained: hosts already serviced this campaign (skipped, landing space)
    # parallel: K>1 splits the drain hosts into K capacity-balanced lane
    # GROUPS up front: a step may land VMs only on never-drained hosts or
    # hosts of its own group, so dependency chains never cross groups and
    # K groups yield K concurrent-safe lanes even with no marked/spare
    # landing hosts (fresh campaign start). A VM landing on a same-group
    # host that a later step drains is re-evicted by that drain step
    # (printed again, marked 're-move from'). Lanes then pack whole
    # chains. K=1 (default) output is unchanged (no groups, no re-moves).
    # lane_out: DIR also writes one executable script per lane.
    """
    hosts: {short: {short, fqdn, state, status, cap_mb, used_mb, cap_vcpu,
                    used_vcpu, items[{name,ram_mb,vcpus}], immovable}}
    to_patch: set of short names to drain (enabled others only landing
    space; DISABLED hosts are neither drained nor landing space).
    Prints the plan; no OpenStack calls: unit-testable.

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
    sensitive: optional set of instance UUIDs whose migrations tolerate a
    network gap poorly. Packing/assignment is deliberately unchanged
    (sensitivity must not degrade fit quality); only the PRINTED commands
    change: flagged instances are emitted last within each target under a
    'COORDINATE FIRST' note naming the owning projects, so the operator
    can run the bulk and arrange windows meanwhile.
    """
    sens = sensitive or set()
    n_sens = 0
    up = [h for h in hosts.values() if h['state'] == 'UP']
    drain = [h for h in up if h['status'] == 'ENABLED' and h['short'] in to_patch]
    spares = [h for h in up if h['status'] == 'DISABLED']
    down = [h for h in hosts.values() if h['state'] != 'UP']
    # land: hosts this plan may use at all. DISABLED hosts are excluded
    # from drain AND landing: while an older plan is still running it
    # disables hosts it has drained, and a re-run must not land VMs on
    # them before that plan's maintenance is done (enable + mark returns
    # a host to the landing pool).
    land = [h for h in up if h['status'] != 'DISABLED']
    total_c = sum(h['cap_mb'] for h in land) / 1024
    total_u = sum(h['used_mb'] for h in land) / 1024
    free = {s: h['cap_mb'] - h['used_mb'] for s, h in hosts.items()
            if h['state'] == 'UP' and h['status'] != 'DISABLED'}
    free_vcpu = {s: h['cap_vcpu'] - h['used_vcpu'] for s, h in hosts.items()
                 if h['state'] == 'UP' and h['status'] != 'DISABLED'}
    # Disk is a third constraint only on hosts/aggregates with local disk
    # (placement DISK_GB inventory); None = not tracked, constraint off.
    free_disk = {s: h['cap_disk'] - h['used_disk'] for s, h in hosts.items()
                 if (h['state'] == 'UP' and h['status'] != 'DISABLED'
                     and h.get('cap_disk'))}
    # NumInstancesFilter ledger: remaining VM slots per host (None =
    # instance count unknown, constraint off for that host).
    inst_left = {s: (max_inst - h['n_inst'])
                 if (max_inst and h.get('n_inst') is not None)
                 else None for s, h in hosts.items()
                 if h['state'] == 'UP' and h['status'] != 'DISABLED'}

    for short in to_patch:
        if short not in hosts:
            print(f'WARNING: {short} not found in {scope_label}')
    print(f'Scope {scope_label}: {len(up)} up ({len(drain)} to drain, '
          f'{len(spares)} disabled (fully excluded), {len(down)} down)')
    total_cv = sum(h['cap_vcpu'] for h in land)
    total_uv = sum(h['used_vcpu'] for h in land)
    print(f'Pool RAM (enabled hosts — disabled hold nothing back): '
          f'{total_u:.0f} GB used of {total_c:.0f} GB '
          f'(headroom {total_c - total_u:.0f} GB)')
    print(f'Pool vCPU (enabled hosts): {total_uv:.0f} used of {total_cv:.0f} '
          f'(overcommitted ceiling) (headroom {total_cv - total_uv:.0f})')
    if spares:
        d_gb = sum(h['cap_mb'] for h in spares) / 1024
        du_gb = sum(h['used_mb'] for h in spares) / 1024
        print(f'NOTE: {len(spares)} DISABLED host(s) carry {du_gb:.0f} GB on '
              f'{d_gb:.0f} GB capacity — neither drained nor landing space; '
              f'enable + mark to return them to the pool.')
    if free_disk:
        cd = sum(h['cap_disk'] for h in land if h.get('cap_disk'))
        ud = sum(h['used_disk'] for h in land if h.get('cap_disk'))
        print(f'Pool DISK (enabled local-disk hosts only): {ud:.0f} GB used of '
              f'{cd:.0f} GB (headroom {cd - ud:.0f} GB)')
    for h in down:
        print(f'NOTE: {h["short"]} is DOWN: capacity not counted')
    if exclude:
        print('NOTE: pending host(s) of other stored lane(s) excluded '
              'from this run (neither drained nor landing space, that '
              'lane is still in progress): ' + ', '.join(sorted(exclude)))
    for h in up:
        if max_inst and h.get('n_inst') is not None \
                and h['n_inst'] >= max_inst:
            print(f'NOTE: {h["short"]} holds {h["n_inst"]} VMs, at the '
                  f'scheduler cap max_instances_per_host ({max_inst}): it '
                  f'cannot receive migrations (NumInstancesFilter)')
        elif max_inst and h.get('n_inst') is None:
            print(f'WARNING: {h["short"]}: instance count UNKNOWN '
                  f'(no running_vms, no DB fallback): the cap '
                  f'max_instances_per_host={max_inst} cannot be enforced '
                  f'here — verify this host before migrating into it')
    for h in spares:
        if h['used_mb'] > 0:
            print(f'WARNING: {h["short"]} is DISABLED but still holds '
                  f'{h["used_mb"]/1024:.0f} GB — disabled hosts are excluded '
                  f'from the plan entirely (never drained, never landing '
                  f'space), so those VMs stay put. Enable the host to use '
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
                  f'+ pool use ({total_u:.0f} GB) exceeds pool capacity '
                  f'({total_c:.0f} GB) — cannot drain alone')
        if h['cap_vcpu'] + total_uv > total_cv:
            print(f'WARNING: {h["short"]}: own vcpu capacity ({h["cap_vcpu"]:.0f}) '
                  f'+ pool use ({total_uv:.0f}) exceeds pool vcpu capacity '
                  f'({total_cv:.0f}) — cannot drain alone')
    if free_disk:
        cd = sum(h['cap_disk'] for h in land if h.get('cap_disk'))
        ud = sum(h['used_disk'] for h in land if h.get('cap_disk'))
        for h in drain:
            if not h.get('cap_disk'):
                continue
            if h['cap_disk'] + ud > cd:
                print(f'WARNING: {h["short"]}: own disk capacity ({h["cap_disk"]:.0f} GB) '
                      f'+ pool disk use ({ud:.0f} GB) exceeds pool disk capacity '
                      f'({cd:.0f} GB) — cannot drain its local-disk VMs alone')

    # Drain smallest-used first; worst-fit: biggest VM first onto the target
    # with the most free RAM
    order = sorted(drain, key=lambda h: h['used_mb'])
    patched = {h['short'] for h in order}
    if maintained:
        print('Maintained and skipped (replanned from live state): '
              + ', '.join(sorted(maintained)))
    print('\nDrain order (ascending used RAM): '
          + ', '.join(h['short'] for h in order)
          + '\n')

    # Parallel mode: split the drain hosts into lane GROUPS up front
    # (snake draft over capacity-descending order = balanced per-group
    # capacity). A step may land VMs only on never-drained hosts or on
    # hosts of its own group: landing on another group's host is unsafe
    # concurrently even if an earlier GLOBAL step drained it, because
    # cross-lane execution order is unknowable. Within a group,
    # landing on a future-drain host is safe: the drain step re-evicts
    # the VM (carried dict below) and the chain keeps both steps in one
    # lane, in global order. Chains therefore never cross groups, and
    # the group count is an achievable lane count even at campaign
    # start, when no settled landing capacity exists yet.
    group_of = {}
    carried = {}
    if parallel > 1 and len(order) > 1:
        k_req = min(parallel, len(order))
        bycap = sorted(order, key=lambda h: -h['cap_mb'])
        groups = [[] for _ in range(k_req)]
        for n, hh in enumerate(bycap):
            r, c = divmod(n, k_req)
            groups[c if r % 2 == 0 else k_req - 1 - c].append(hh)
        for j, g in enumerate(groups):
            group_of.update({hh['short']: j for hh in g})
        nf_gb = sum(v for s_, v in free.items() if s_ not in patched) / 1024
        print(f'Parallel packing: drain hosts split into {k_req} '
              'capacity-balanced group(s); a step may land only on '
              'never-drained hosts or hosts of its own group, and VMs '
              'landing on a same-group host that a later step drains are '
              're-evicted by that step (printed as re-move).')
        for j, g in enumerate(groups):
            cg = sum(hh['cap_mb'] for hh in g) / 1024
            ug = sum(hh['used_mb'] for hh in g) / 1024
            for hh in g:
                if hh['cap_mb'] / 1024 + ug > cg + nf_gb:
                    print(f'WARNING: lane group {chr(65 + j)}: '
                          f'{hh["short"]}: own capacity '
                          f'({hh["cap_mb"]/1024:.0f} GB) + group use '
                          f'({ug:.0f} GB) exceeds group capacity '
                          f'({cg:.0f} GB) plus all never-drained space '
                          f'({nf_gb:.0f} GB) — this group cannot drain '
                          'on its own; lower --parallel')
        print()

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
        # In parallel mode also prefer targets that NO step of the plan
        # drains: a step that lands VMs only on never-drained hosts has
        # no ordering dependency on any other step and can run in its
        # own lane concurrently. Drained-earlier hosts stay allowed as
        # fallback (they create a same-lane chain dependency). Parallel
        # mode additionally RESTRICTS targets to never-drained hosts and
        # its own lane group (see group_of above): another group's
        # hosts, even ones an earlier global step drained, may not have
        # run that step yet when this lane lands into them.
        if parallel > 1:
            rank = lambda n: (n in patched, n in future, -free[n])
        else:
            rank = lambda n: (n in future, -free[n])
        # In parallel mode this step's drain also includes VMs an
        # earlier step landed here (carried): without re-evicting them
        # the host never goes EMPTY and the lane stalls at it.
        step_items = h['items'] + carried.pop(h['short'], []) if parallel > 1 \
            else h['items']
        for item in sorted(step_items, key=lambda x: -x['ram_mb']):
            placed = False
            for t in sorted(free, key=rank):
                if (t == h['short'] or t in exclude
                        or (parallel > 1 and t in patched
                            and group_of.get(t)
                            != group_of.get(h['short']))
                        or free[t] < item['ram_mb']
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
                if parallel > 1 and t in future:
                    ci = dict(item)
                    ci['moved_from'] = h['short']
                    carried.setdefault(t, []).append(ci)
                placed = True
                break
            if not placed:
                unplaced.append(item)
        used_gb = sum(i['ram_mb'] for i in h['items']) / 1024
        blk = []
        blk.append(f'# Step {step:2d}: drain {h["short"]} '
                   f'({len(h["items"])} VMs, {used_gb:.0f} GB)')
        blk.append(f'./hypervisor.py disable {h["short"]}   '
                   f'# first: stop new scheduling')
        blk.append('# run these migrations (e.g. in another terminal):')
        coord = ('# NOTE COORDINATE FIRST: live-migration sensitive '
                 '(network gap) — agree a window with the owners:')
        for t, moved in assign.items():
            flagged = [i for i in moved if i.get('id') in sens]
            norm = [i for i in moved if i.get('id') not in sens]
            if batch:
                ids = [i['id'] for i in norm if i.get('id')]
                if ids:
                    n_re = sum(1 for i in norm if i.get('moved_from'))
                    tail = f' (incl. {n_re} re-move(s))' if n_re else ''
                    blk.append('./migrate.py instance ' + ' '.join(ids) +
                               f' {t} --assume-yes   # {len(ids)} VM(s){tail}')
            for i in norm:
                if not i.get('id'):
                    blk.append(f'# lump, no list pasted: '
                               f'./migrate.py drain {h["short"]} --assume-yes  '
                               f'# {i["ram_mb"]/1024:.0f} GB')
                elif not batch:
                    proj = f'  ({i["project"]})' if i.get('project') else ''
                    rem = (f'  (re-move from {i["moved_from"]})'
                           if i.get('moved_from') else '')
                    blk.append(f'./migrate.py instance {i["id"]} {t} '
                               f'--assume-yes   '
                               f'# {i["name"]}{proj}{rem}  {i.get("flavor", "?")}  '
                               f'{i["vcpus"]} vCPU  {i["ram_mb"]/1024:.0f} GB')
            if flagged:
                n_sens += len(flagged)
                blk.append(coord)
                if batch:
                    fids = [i['id'] for i in flagged]
                    projs = ', '.join(sorted({i.get('project') or '?'
                                              for i in flagged}))
                    who = ', '.join(f"{i['id']} = {i['name']}"
                                    for i in flagged)
                    blk.append('./migrate.py instance ' + ' '.join(fids) +
                               f' {t} --assume-yes   # {len(fids)} SENSITIVE '
                               f'VM(s), projects: {projs} — ' + who)
                else:
                    for i in flagged:
                        proj = f'  ({i["project"]})' if i.get('project') else ''
                        rem = (f'  (re-move from {i["moved_from"]})'
                               if i.get('moved_from') else '')
                        blk.append(f'./migrate.py instance {i["id"]} {t} '
                                   f'--assume-yes   '
                                   f'# {i["name"]}{proj}{rem}  '
                                   f'{i.get("flavor", "?")}  '
                                   f'{i["vcpus"]} vCPU  '
                                   f'{i["ram_mb"]/1024:.0f} GB')

        if unplaced:
            blk.append(f'    !! no fit for: '
                       + ', '.join(f'{i["name"]} ({i["ram_mb"]/1024:.0f} GB)'
                                   for i in unplaced))
            failed.append(h['short'])
        blk.append(f'# >>> {h["short"]} is now EMPTY and DISABLED: ready for '
                   f'maintenance ({fix_label})')
        blk.append(f'# >>> once maintenance is done and nova-compute is '
                   f'back up:')
        blk.append(f'./hypervisor.py enable {h["short"]}')
        blk.append(f'./maintenance.py mark {h["short"]}   '
                   f'# next plan run will resume past this host')
        # host returns after fix, empty
        free[h['short']] = h['cap_mb']
        free_vcpu[h['short']] = h['cap_vcpu']
        if h['short'] in free_disk:
            free_disk[h['short']] = h['cap_disk']
        if inst_left.get(h['short']) is not None:
            inst_left[h['short']] = max_inst
        steps.append({'short': h['short'], 'assign': assign,
                      'unplaced': unplaced, 'lines': blk,
                      'used_gb': used_gb})

    # Lanes: K>1 groups steps into lanes that run CONCURRENTLY in
    # separate terminals. Safety condition: a migration landing on a
    # host that another step drains is only safe if that step completed
    # first in the SAME lane (host emptied, maintained, re-enabled);
    # across concurrent lanes the ordering is unknown, so dependent
    # steps must share a lane. Build dependency edges step ->
    # step-draining-its-landing-host; the connected components
    # ("chains") are the atomic lane units, and their count is the
    # maximum number of concurrent-safe lanes. With parallel>1 the
    # packing restricts landings to never-drained hosts plus the
    # step's own lane group, so chains never cross groups and the
    # group count is achievable even when no settled landing capacity
    # exists (fresh campaign start); intra-group future-drain landings
    # stay legal because the drain step re-evicts what landed on it
    # (carried), keeping the host's EMPTY promise end-to-end.
    # Caveat that stays true: during pre-copy placement holds each
    # migrating VM on source AND target, so instantaneous usage is up
    # to K lanes' in-flight VM RAM above plan numbers — swallowed by
    # headroom since targets are never planned near-full. Run ONE plan;
    # lanes must not re-plan while other lanes work, and each host is
    # marked only by its own lane.
    drain_at = {s['short']: i for i, s in enumerate(steps)}
    parent = list(range(len(steps)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for i, s in enumerate(steps):
        for t in s['assign']:
            j = drain_at.get(t)
            if j is not None:
                a, b = find(i), find(j)
                if a != b:
                    parent[a] = b
    comp = {}
    for i in range(len(steps)):
        comp.setdefault(find(i), []).append(i)
    chains = [sorted(c) for c in comp.values()]

    k = 1 if parallel <= 1 else min(parallel, len(chains))
    lanes = [list(range(len(steps)))]
    if k > 1:
        lanes = [[] for _ in range(k)]
        chain_gb = [sum(steps[i]['used_gb'] for i in c) for c in chains]
        load = [0.0] * k
        cnt = [0] * k
        # greedy: whole chains, largest first, into the lightest lane;
        # ties in GB (e.g. zero-VM drains) spread by chain count so no
        # lane is left empty while chains remain
        for c in sorted(range(len(chains)), key=lambda c: -chain_gb[c]):
            j = min(range(k), key=lambda n: (load[n], cnt[n]))
            lanes[j].extend(chains[c])
            load[j] += chain_gb[c]
            cnt[j] += 1
        for lane in lanes:
            lane.sort()          # keep global step order within a lane
    names = [chr(ord('A') + j) for j in range(k)]
    if k > 1:
        # Tag COORDINATE FIRST notes with their lane: owner outreach
        # quotes this line, and the lane says which terminal's sequence
        # actually runs that migration. Rewrite happens before both the
        # print below and the lane-script write, so both carry it.
        for j, lane in enumerate(lanes):
            for i in lane:
                steps[i]['lines'] = [
                    ln.replace('# NOTE COORDINATE FIRST:',
                               f'# NOTE COORDINATE FIRST (LANE {names[j]}):',
                               1)
                    if ln.startswith('# NOTE COORDINATE FIRST:') else ln
                    for ln in steps[i]['lines']]
    if lane_record is not None and k > 1:
        # Persistable lane membership: action_plan stores this in the
        # state file so a per-lane re-plan knows which other-lane hosts
        # are still in progress and must be excluded.
        lane_record[scope_label] = {
            names[j]: [steps[i]['short'] for i in lane]
            for j, lane in enumerate(lanes)}
    if parallel > 1 and len(chains) < parallel:
        print(f'NOTE: this plan has only {len(chains)} independent '
              f'chain(s), so the maximum safe number of concurrent lanes '
              f'is {len(chains)} (requested {parallel})'
              + (': run it as one sequential lane.' if len(chains) == 1
                 else '.'))
        print()
    if k > 1:
        print(f'Lanes ({k} lanes, whole dependency chains kept per lane, '
              f'balanced by GB — up to {len(chains)} concurrent-safe '
              'lanes possible here; one terminal per lane, run them '
              'concurrently):')
        for j, lane in enumerate(lanes):
            print(f'  LANE {names[j]}: '
                  f'{", ".join(steps[i]["short"] for i in lane)} '
                  f'({load[j]:.0f} GB)')
        print()
        print('Re-plan inside a lane (after marking each finished step; '
              'pending hosts of the other lanes are auto-excluded from '
              'drain and landing):')
        for j, lane in enumerate(lanes):
            print(f'  lane {names[j]}: ./maintenance.py plan -a '
                  + scope_label + replan_opts + ' '
                  + ' '.join(steps[i]['short'] for i in lane))
        print()
    for j, lane in enumerate(lanes):
        if k > 1:
            print(f'# ===== LANE {names[j]}: run these steps in order '
                  f'=====', flush=False)
        for i in lane:
            for ln in steps[i]['lines']:
                print(ln)
        if k > 1:
            print()

    if n_sens:
        print(f'# NOTE: {n_sens} sensitive migration(s) flagged above — '
              f'notify the listed projects and agree windows before '
              f'running those lines')
    print('-----')
    print('Plan feasible: '
          + (f'NO, steps for: {", ".join(failed)}' if failed else 'yes, all steps'))
    if lane_out and steps:
        os.makedirs(lane_out, exist_ok=True)
        written = []
        for j, lane in enumerate(lanes):
            path = os.path.join(lane_out, f'lane-{names[j].lower()}.sh')
            with open(path, 'w') as f:
                f.write('#!/usr/bin/env bash\n')
                f.write(f'# maintenance lane {names[j]}: '
                        + ', '.join(steps[i]['short'] for i in lane) + '\n')
                for i in lane:
                    for ln in steps[i]['lines']:
                        f.write(ln + '\n')
            os.chmod(path, 0o755)
            written.append(path)
        print('# lane scripts written: ' + ' '.join(written))
    return steps


# ---------------------------------------------------------------------
# Main action
# ---------------------------------------------------------------------
def action_plan():
    if not options.aggregate:
        himutils.fatal('Specify an aggregate with -a, e.g.: '
                       'plan -a central1 [host ...]')
    scope, agg_names = resolve_scope()
    agg_label = ','.join(sorted(agg_names))

    state = load_state()
    maintained = {s_ for s_ in scope if s_ in state}
    # Per-lane re-planning: when lane groups are stored (plan --parallel
    # printed them), hosts of the OTHER lanes that are not marked yet are
    # still being worked in another terminal: exclude them from drain and
    # from landing, exactly the guarantee the printed plan was built on.
    lanes_map = state.get('_lanes', {}).get(agg_label, {})
    mine = set(options.source) if options.source else set()
    pending_other = pending_other_lanes(lanes_map, maintained, mine)
    if not mine and lanes_map:
        groups = '; '.join(f'{n}: {", ".join(g)}'
                           for n, g in sorted(lanes_map.items()))
        himutils.info('Stored lane groups active for this aggregate — '
                      're-plan a single lane with plan -a '
                      f'{agg_label} <lane hosts>. Groups: {groups}')
    remaining = (scope - maintained) - pending_other
    if maintained:
        himutils.info(f'Resuming: {len(maintained)} host(s) already marked as '
                      f'maintained, planning the remaining {len(remaining)}')
    if not remaining:
        himutils.info('All hosts in scope are marked maintained. '
                      'Use unmark to redo one.')
        return

    ctx = gather_context()
    hosts = {}
    max_inst = MAX_INSTANCES_PER_HOST
    cfgv = nc.get_config('openstack', 'max_instances_per_host')
    if cfgv is not None:
        max_inst = int(cfgv)   # 0 disables the constraint + the call
    for aggregate in sorted(agg_names):
        hosts.update(collect_hosts(aggregate, remaining, ctx, max_inst))
    fix_label = 'maintenance by operator — ssh/ansible/console'
    sens = set()
    sensfile = getattr(options, 'sensitive', None)
    if sensfile:
        try:
            with open(sensfile) as fh:
                for tok in fh.read().replace(',', ' ').split():
                    sens.add(tok.strip())
        except OSError as exc:
            himutils.fatal(f'Cannot read --sensitive file: {exc}')
        known = {i['id'] for hh in hosts.values()
                 for i in hh['items'] if i.get('id')}
        stale = sorted(sens - known)
        if stale:
            himutils.warning(
                f'--sensitive: {len(stale)} UUID(s) not found in scope '
                f'(stale list?): {" ".join(stale[:10])}')
            sens -= set(stale)
    parallel = 1
    par = getattr(options, 'parallel', None)
    if par is not None:
        try:
            parallel = int(par)
        except ValueError:
            himutils.fatal(f'--parallel needs an integer, got: {par!r}')
        if parallel < 1:
            himutils.fatal('--parallel needs K >= 1')
    lane_out = getattr(options, 'lane_out', None)
    # options that shape the plan and must survive a per-lane re-run
    # (--parallel deliberately not inherited: a lane is one sequence)
    replan_opts = ' --batch' if options.batch else ''
    if sensfile:
        replan_opts += f' --sensitive {shlex.quote(str(sensfile))}'
    lane_rec = {}
    build_plan(hosts, remaining, agg_label, fix_label, maintained,
               options.batch, max_inst, sens,
               parallel=parallel, lane_out=lane_out,
               exclude=pending_other, lane_record=lane_rec,
               replan_opts=replan_opts)
    if not mine:
        # Only a full-scope run owns the campaign lane split: with
        # --parallel it (re)defines the groups, without it the split is
        # dropped. A lane-scoped re-run never writes the state.
        new = lane_rec.get(agg_label)
        if update_lane_state(agg_label, new):
            himutils.info(
                'Lane groups stored for per-lane re-planning '
                f'({STATE_FILE}); clear resets the campaign'
                if new else
                'Stored lane groups for this aggregate dropped: '
                'planning it as one sequential campaign')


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
