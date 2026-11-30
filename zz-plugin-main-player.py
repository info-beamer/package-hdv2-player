import random, time, threading
from itertools import count
from collections import namedtuple, defaultdict

from player_plugin import (
    log, sleep_until, start_worker,
    local_time, tv_power,
    synced_lua_call,
    common_config, local_config,
    Plugin, rpc_call
)

PRELOAD = 1
MAX_SUSPEND_DEPTH = 4

INTERRUPT_PRELOAD = 0.5

Item = namedtuple(
    "Item",
    "config_hash item_idx duration cnt rnd ovr"
)

FALLBACK_ITEM = Item( # will trigger fallback on lua display
    config_hash = '',
    item_idx = -1,
    duration = 5,
    cnt = 0,
    rnd = 0,
    ovr = [],
)

class AlternativeLooper(object):
    def __init__(self):
        self._count = count(0).next
    def next(self):
        return self._count() % (1*2*3*4*5*6*7*8*9*10)

TagFilter = namedtuple(
    "TagFilter",
    "selector cycles"
)

class TriggerState(object):
    def __init__(self, selector, cycles):
        self.selector = selector
        self.cycles_left = cycles
        self.item_idx = -1

    def __repr__(self):
        return "TriggerState(selector=%r, cycles_left=%r, item_idx=%r)" % (
            self.selector, self.cycles_left, self.item_idx
        )

def get_slot_tags(item):
    tags = set(item['asset']['tags'])
    extra_tags = item.get('extra_tags')
    if extra_tags:
        tags |= set(tag.strip() for tag in extra_tags.split(',') if tag.strip())
    return tags

def parse_selectors(selectors):
    if not isinstance(selectors, list) or not selectors:
        raise ValueError("invalid selectors value")
    parsed = []
    for tags in selectors:
        if not isinstance(tags, list) or not tags:
            raise ValueError("invalid selector tag group")
        if not all(isinstance(tag, basestring) and tag for tag in tags):
            raise ValueError("invalid tag value")
        parsed.append(set(tags))
    return parsed

def match_selector(selector, tags):
    log("match filter: %r %r" % (selector, tags))
    if isinstance(selector, unicode):
        return selector in tags
    elif isinstance(selector, list):
        return any(
            set(tag_set).issubset(tags)
            for tag_set in selector
        )
    return False

class ItemGenerator(object):
    def __init__(self):
        # zero-indexed offset into the playlist. Start
        # with -1 so the initial item after incrementing
        # is item 0.
        self._item_idx = -1
        self._item_idx_count = defaultdict(AlternativeLooper)

        self._tag_filters = []
        self._tag_filter_cycle = 0

        self._trigger = None

    def reset_tag_filter(self):
        self._tag_filters = []
        self._tag_filter_cycle = 0

    def apply_tag_filter(self, tag_filter):
        log('appended tag filter: %r' % (tag_filter,))
        self._tag_filters.append(tag_filter)

    def _has_matching_trigger_slot(self, config, selector):
        for item in config.playlist:
            if match_selector(selector, get_slot_tags(item)):
                return True
        return False

    def start_trigger(self, selector, cycles=1, on_active='ignore'):
        if self._trigger is not None:
            if on_active == 'ignore':
                log('trigger already active (%r), ignoring' % (self._trigger,))
                return False
            log('trigger already active (%r), restarting' % (self._trigger,))

        config = common_config()
        if config is None:
            log('no common config, ignoring trigger')
            return False

        if not self._has_matching_trigger_slot(config, selector):
            log('no playlist slot matches trigger selector %r, ignoring' % (selector,))
            return False

        self._trigger = TriggerState(selector, cycles)
        log('activated trigger: %r' % (self._trigger,))
        return True

    def cancel_trigger(self):
        if self._trigger is None:
            log('no active trigger to cancel')
            return False
        log('cancelled trigger: %r' % (self._trigger,))
        self._trigger = None
        return True

    def _build_item(self, config, item_idx, now):
        item = config.playlist[item_idx]
        overlay_groups = config.overlay_groups

        duration = item['duration']
        if duration == 0: # auto duration?
            duration = 10
            metadata = item['asset']['metadata']
            if 'duration' in metadata:
                duration = metadata['duration']

        # Ensure there's at least a small gap between
        # the end of playback of the previous item and
        # the preloading of the next one.
        duration = max(PRELOAD + 1, duration)

        potential_overlay_groups = []
        for overlay_group in overlay_groups:
            # Try to filter out overlay groups that cannot
            # possibly match. Those conditions not handled
            # here are decided within the Lua code on each
            # individual display as they depend on the base
            # asset playing. As that depends on the device,
            # it cannot be decided here.
            active = True
            for condition in overlay_group.get('conditions', ()):
                condition_type = condition['condition_type']
                if condition_type == 'schedule':
                    active = active and condition['schedule'].is_active_at(now)
                elif condition_type == 'slot_type':
                    active = active and (
                        condition['slot_type'] == item['slot_type']
                    )
                elif condition_type == 'not_slot_type':
                    active = active and (
                        condition['slot_type'] != item['slot_type']
                    )
            if active:
                potential_overlay_groups.append(overlay_group['_id'])

        return Item(
            config_hash = config.config_hash,
            item_idx = item_idx + 1,
            duration = duration,
            cnt = self._item_idx_count[item_idx].next(),
            rnd = random.randint(0, 2**20),
            ovr = potential_overlay_groups,
        )

    def _get_next_trigger_item(self, config, now):
        playlist = config.playlist
        while self._trigger is not None:
            trigger = self._trigger

            # Scan remaining slots in the current cycle (ignoring schedule)
            for idx in xrange(trigger.item_idx + 1, len(playlist)):
                if match_selector(trigger.selector, get_slot_tags(playlist[idx])):
                    trigger.item_idx = idx
                    return self._build_item(config, idx, now)

            # End of playlist reached for current trigger cycle
            if trigger.cycles_left is not None:
                trigger.cycles_left -= 1
                if trigger.cycles_left <= 0:
                    log('trigger finished: %r' % (trigger,))
                    self._trigger = None
                    return None

            # Start next cycle from the beginning of the playlist
            if trigger.item_idx == -1:
                # Full scan from start found no matching slots (e.g. config changed)
                log('trigger has no matching slots anymore, clearing: %r' % (trigger,))
                self._trigger = None
                return None
            trigger.item_idx = -1

        return None

    def has_playable_item(self):
        config = common_config()
        if config is None:
            log("no common config")
            return False

        playlist = config.playlist
        if self._trigger is not None:
            if self._has_matching_trigger_slot(config, self._trigger.selector):
                return True

        now = time.time()
        selector = self._tag_filters[0].selector if self._tag_filters else None
        for item in playlist:
            if not item['schedule'].is_active_at(now):
                continue
            if selector is not None and not match_selector(selector, get_slot_tags(item)):
                continue
            return True
        return False

    def get_next(self):
        config = common_config()
        if config is None:
            log("no common config")
            return None

        now = time.time()

        # Prioritize active trigger over normal scheduled playlist
        if self._trigger is not None:
            trigger_item = self._get_next_trigger_item(config, now)
            if trigger_item is not None:
                return trigger_item

        # find next playable item within the common playlist
        playlist = config.playlist
        if not playlist:
            return None

        for probe in xrange(len(playlist)):
            self._item_idx = (self._item_idx + 1) % len(playlist)

            # At start of playlist with filters: See if filter expires
            if self._item_idx == 0 and self._tag_filters:
                self._tag_filter_cycle += 1
                log("next round. tag filter cycle %d" % self._tag_filter_cycle)
                max_cycles = self._tag_filters[0].cycles
                if max_cycles is not None and self._tag_filter_cycle > max_cycles:
                    self._tag_filters.pop(0)

            item = playlist[self._item_idx]
            if not item['schedule'].is_active_at(now):
                continue

            if self._tag_filters:
                selector = self._tag_filters[0].selector
                if not match_selector(selector, get_slot_tags(item)):
                    continue

            return self._build_item(config, self._item_idx, now)

        # No playable item found?
        return None

class MainPlayer(Plugin):
    def __init__(self):
        self._lock = threading.Lock()
        self._item_generator = ItemGenerator()
        self._play_next_interrupt = threading.Event()
        start_worker(self.scheduler)

    @rpc_call
    def reset_filter(self):
        with self._lock:
            self._item_generator.reset_tag_filter()

    @rpc_call
    def add_filter(self, selectors, cycles=None):
        if not isinstance(selectors, list):
            raise ValueError("invalid selectors value")
        selector = [set(tags) for tags in selectors]
        if cycles is not None:
            cycles = int(cycles)
        with self._lock:
            self._item_generator.apply_tag_filter(TagFilter(
                selector, cycles
            ))

    @rpc_call
    def set_filter(self, selectors, cycles=None):
        if not isinstance(selectors, list):
            raise ValueError("invalid selectors value")
        selector = [set(tags) for tags in selectors]
        if cycles is not None:
            cycles = int(cycles)
        with self._lock:
            self._item_generator.reset_tag_filter()
            self._item_generator.apply_tag_filter(TagFilter(
                selector, cycles
            ))

    @rpc_call
    def play_next(self):
        log('triggering next item')
        with self._lock:
            self._play_next_interrupt.set()

    @rpc_call
    def trigger(self, selectors, cycles=1, on_active='ignore'):
        selector = parse_selectors(selectors)
        if cycles is not None:
            cycles = int(cycles)
            if cycles < 1:
                raise ValueError("cycles must be >= 1")
        if on_active not in ('ignore', 'restart'):
            raise ValueError("invalid on_active mode: %r" % (on_active,))
        with self._lock:
            if self._item_generator.start_trigger(selector, cycles, on_active):
                self._play_next_interrupt.set()

    @rpc_call
    def cancel_trigger(self):
        with self._lock:
            if self._item_generator.cancel_trigger():
                self._play_next_interrupt.set()

    def scheduler(self, should_stop):
        next_switch = local_time() + 0.1 + PRELOAD
        suspend_depth = 0

        while not should_stop():
            # Wake up PRELOAD seconds before the next switch..
            # .. unless interrupted
            if not sleep_until(
                next_switch - PRELOAD,
                self._play_next_interrupt
            ):
                # Interrupted?
                log("Interrupted. Playing next item in %.2fs" % INTERRUPT_PRELOAD)
                next_switch = local_time() + INTERRUPT_PRELOAD

            # Decide on next item
            should_blank = local_config().blank
            with self._lock:
                self._play_next_interrupt.clear()
                if suspend_depth > 0:
                    has_item = self._item_generator.has_playable_item()
                    item = None
                else:
                    has_item = False
                    item = self._item_generator.get_next()

            if suspend_depth > 0:
                if has_item:
                    log("items returning. exiting fallback soon")
                    item = FALLBACK_ITEM
                    suspend_depth -= 1
                else:
                    log("nothing scheduled. using fallback")
                    item = FALLBACK_ITEM
                    if should_blank:
                        suspend_depth = min(MAX_SUSPEND_DEPTH, suspend_depth + 1)
            elif item is None:
                log("nothing scheduled. using fallback")
                item = FALLBACK_ITEM
                if should_blank:
                    # Every time no item is scheduled, suspend_depth
                    # gets increased if setup is configured to suspend
                    # displays. Once MAX_SUSPEND_DEPTH is reached, the
                    # screen is turned off.
                    suspend_depth = min(MAX_SUSPEND_DEPTH, suspend_depth + 1)

            log("next up: %r" % (item,))

            # Set display power status
            tv_power(on = suspend_depth < MAX_SUSPEND_DEPTH or not should_blank)

            # Send preloading instruction to peers. Note that
            # this eats into the preload time as it's scheduled
            # slightly into the future.
            synced_lua_call(0.25, 'preload', item._asdict())

            # Now figure out how much time we have left until
            # the switch. Schedule switching accordingly.
            switch_time = next_switch - local_time()
            log("switching time is %f" % (switch_time,))
            synced_lua_call(switch_time, 'switch')

            # Sleep until all screens have switched
            sleep_until(next_switch)

            # Content has switched now. Decide when to switch next.
            next_switch = next_switch + item.duration
