"""
The only continuously running script. If fails, gets restarted by corresponding service file.

Listens to Firebase and refreshes heating control config, schedules and overrides.
Generates condensed schedule (weekly cycle + overrides) for next n days based on latest info got.
If successful, uploads condensed schedule to Firebase.

Usual logging and reporting.
"""

from utils.project import *
from utils.room_registry import read_request_rows, request_marker_rows, load_room_configuration
from utils.weekly_cycle_config import weekly_presence
from utils.room_master_off import closure_days, read_closures
from utils.warming_config import update_warming_csv
from services.room_id_scheduler import LocalWeeklyBaseline, refresh_registry
from utils.scheduling_temperature import get_scheduling_external_temperature
from utils.heating_targets import (request_temperature, request_time, request_duration,
                                   warming_parameters, cycle_off_requests, cycle_off_mode)

export_path_prefix = ""
#export_path_prefix = "dev/"

#region Initialize settings and else
report('\nINITIALIZE')
startup_time = time.time()
rooms_info = get_rooms_info()

heating_config = load_json_to_dict(f'{export_path_prefix}config/heating_control_config.json')
heating_config_update_info = {'update_needed':True,'last_updated':None}

# QR requests are retired. Old Sheets/webhooks may still exist, but are not inputs.
update_needed = {'override_rooms': True, 'override_cycles': True}
last_update = {'override_rooms': None, 'override_cycles': None}
update_ids = {key: heating_config[key + '_id'] for key in update_needed}
local_scheduling_files_relative_path = f'{export_path_prefix}config/scheduling/local_scheduling_files'
export_paths = {key: local_scheduling_files_relative_path + '/' + key + '.csv' for key in update_needed}
room_registry_update_info = {'update_needed': True}
weekly_baseline = LocalWeeklyBaseline(os.path.join(get_project_root(), 'config/weekly_cycle.json'), rooms_info)
weekly_baseline.refresh()

schedule = None
presence_with_override = None
requested_temps = None
cycle_off_modes = None
schedule_update_info = {'update_needed':True,'last_updated':None}
closure_cache_path = local_scheduling_files_relative_path + '/room_master_off.json'
closure_sync = {}
warming_sync = {}
warming_csv_path = f'{export_path_prefix}config/warming_params.csv'
#endregion

#region Set up Firebase
def update_detected(relative_path, change_contents):
    for change in change_contents:
        path = change.get('path', '').strip('/')
        # JSONNodeAtURL emits a root-level addition as path='', data={key:...}.
        roots = [path.split('/')[0]] if path else list((change.get('data') or {}).keys())
        for root in roots:
            if root == 'heating_control_config':
                heating_config_update_info['update_needed'] = True
                room_registry_update_info['update_needed'] = True
            elif root == 'room_registry':
                room_registry_update_info['update_needed'] = True
            elif root in ('override_rooms', 'override_cycles'):
                update_needed[root] = True

def refresh_local_room_inputs():
    try:
        if weekly_baseline.refresh():
            schedule_update_info['update_needed'] = True
    except Exception as error:
        ServiceException('Could not refresh local weekly baseline', original_exception=error, severity=2)
    try:
        if room_registry_update_info['update_needed']:
            definitions, _ = load_room_configuration(get_project_root())
            def publish(registry):
                system_node.write(registry, 'room_registry')
                system_node.write({'rooms': get_rooms_info(False)}, 'setup')
            refresh_registry(download_google_sheet_to_2D_array,
                heating_config.get('room_registry_id') or heating_config['heating_control_config_id'],
                definitions['rooms'], os.path.join(get_project_root(), 'system/room_registry.json'), publish)
            room_registry_update_info['update_needed'] = False
            update_node.write({'seen_by_updater': True}, 'room_registry')
    except Exception as error:
        # The previous validated registry/weekly snapshot remains operational.
        ServiceException('Could not refresh local room configuration', original_exception=error, severity=2)

update_node = JSONNodeAtURL(node_relative_path='update')
update_node.poll_periodically(interval=5,callback=update_detected)

schedule_node = JSONNodeAtURL(node_relative_path=f'{export_path_prefix}schedule') # Will have: condensed_schedule, condensed_schedule_last_update, cycle_override_schedule (or something to that effect)

system_node = JSONNodeAtURL(node_relative_path='system')
#endregion

#region Update local copy of heating control config
def update_local_heating_control_config():
    if heating_config_update_info['update_needed']:
        report('\nUPDATE HEATING CONFIG')
        success = False
        try:
            old_no_presence_offset =  heating_config['no_presence_offset']
            old_heating_window = heating_config['heating_window']
            heating_control_config_online_version = download_google_sheet_to_2D_array(heating_config['heating_control_config_id'])
            # Sheets omits trailing empty cells; a blank value must not truncate all config columns.
            updated_heating_config = {
                row[0]: row[1] if len(row) > 1 else ''
                for row in heating_control_config_online_version[1:] if row and row[0]
            }
            export_dict_as_json(updated_heating_config,f'{export_path_prefix}config/heating_control_config.json')
            system_node.write({key: '' if updated_heating_config.get(key) is None else updated_heating_config[key]
                               for key in ('admin_message', 'admin_message_en', 'admin_message_priority',
                                           'rain_protection_message', 'rain_protection_message_en', 'rain_protection_message_priority',
                                           'boiler_fault_message', 'boiler_fault_message_en', 'boiler_fault_message_priority')}, 'dashboard')
            new_no_presence_offset = updated_heating_config['no_presence_offset']
            new_heating_window = updated_heating_config['heating_window']
            if old_no_presence_offset != new_no_presence_offset or old_heating_window != new_heating_window:
                schedule_update_info['update_needed'] = True
                        
            heating_config_update_info['update_needed'] = False
            heating_config_update_info['last_updated'] = datetime.now()
            update_node.write({'seen_by_updater':True},'heating_control_config')
            report("Successfully updated local heating control config.")

            generate_and_export_heating_switch(updated_heating_config)
            report("Successfully generated heating switch config.")
            success = True
            return updated_heating_config
        except ModuleException as e:
            ServiceException(f"Module error while trying to update local heating control config", original_exception=e, severity = 2)
        except Exception:
            ServiceException(f"Unexpected error while trying to update local heating control config", severity = 2)
        
        log({f"success_update_local_heating_control_config":success})
#endregion

#region Update heating switch
"""
Generates a json config file from the heating control table.
"""
def generate_and_export_heating_switch(heating_config:dict = None):
    """
    Returns the various master switch states based on the heating config dict.
    """
    report('\nGENERATE HEATING SWITCH')
    try:
        if not heating_config:
            heating_config = load_json_to_dict('config/heating_control_config.json')
        heating_switch = {}
        heating_switch['system'] = int(heating_config['system_on'])
        heating_switch['cycles'] = {cycle:int(heating_config['cycle_'+str(cycle)+'_on']) for cycle in range(1,5)}
        heating_switch['rooms'] = {room: int(heating_config[f'room_{room}_on']) for room in get_rooms_info()}

        system_node.write(heating_switch,'switch')
        system_node.write({'last_updated':timestamp()},'switch')
        export_dict_as_json(heating_switch,'config/heating_switch.json')
    except Exception:
        ServiceException("Couldn't generate system switch")
#endregion

#region Update local copies of scheduling files (weekly cycles, overrides)
"""
If there is an update or if x time has passed since the last update (store last update externally on disk).
"""
def check_scheduling_files_expiry(duration:float):
    """
    Checks whether the specified duration in hours has passed since the last update on any scheduling file.
    If yes, set the path in update_needed dict accordingly.
    """
    report('\nCHECK SCHEDULING FILES EXPIRY')
    success = False
    try:
        report("Checking if updates are due to expiry.", verbose=True)
        for last_update_info in flatten_dict(last_update):
            update_path = list(last_update_info.keys())[0]
            update_time = list(last_update_info.values())[0]
            if update_time:
                if duration < (datetime.now() - update_time).total_seconds()/(60*60):
                    update_nested_dict(update_needed,update_path,True)
            else:
                update_nested_dict(update_needed,update_path,True)
        if 0<len(find_val_in_dict(update_needed,True)):
            report(f"Update needed at: {find_val_in_dict(update_needed,True)}")
        success = True
    except ModuleException as e:
        ServiceException(f"Module error while checking if updates are due to expiry", original_exception=e, severity = 2)
    except Exception:
        ServiceException(f"Unexpected error while checking if updates are due to expiry", severity = 2)
    
    log({f"success_update_expiry_check":success})

def update_local_scheduling_files():
    for path in find_val_in_dict(update_needed, True):
        export_2D_array_to_csv(download_google_sheet_to_2D_array(update_ids[path]), export_paths[path])
        update_needed[path] = False
        last_update[path] = datetime.now()
        schedule_update_info['update_needed'] = True
        update_node.write({'seen_by_updater': True}, path)

def refresh_room_closures():
    """Consume each revision once, even across the updater's 30-minute restarts."""
    sheet_id = heating_config.get('room_master_off_id')
    if not sheet_id:
        closure_sync.clear()
        schedule_update_info['closure_periods'] = {}
        return
    now = time.time()
    if closure_sync.get('id') != sheet_id:
        closure_sync.clear()
        closure_sync['id'] = sheet_id
        schedule_update_info['closure_periods'] = {}
        try:
            cached = load_json_to_dict(closure_cache_path)
            if cached['id'] == sheet_id:
                # Validate disk data before handing it to the live scheduler.
                periods = cached['periods']
                if not all(type(a) is int and type(b) is int and a <= b
                           for intervals in periods.values() for a, b in intervals):
                    raise ValueError('Invalid cached closure dates')
                closure_sync.update(revision=cached['revision'], fetched=float(cached['fetched']))
                schedule_update_info['closure_periods'] = periods
        except (ModuleException, TypeError, KeyError, ValueError, AttributeError):
            pass  # First download or unreadable cache.

    # Capture the revision before download. A concurrent edit remains pending.
    updates = update_node.last_known_state_of_node
    signal = updates.get('room_master_off') if isinstance(updates, dict) else None
    revision = signal.get('revision') if isinstance(signal, dict) else None
    if not (isinstance(revision, str) and len(revision) <= 36 and revision.replace('-', '').isalnum()):
        revision = None
    if ('fetched' in closure_sync and revision == closure_sync.get('revision') and
            0 <= now - closure_sync['fetched'] < 6 * 3600):
        return
    if revision == closure_sync.get('attempt') and now < closure_sync.get('retry', 0):
        return
    try:
        rows = download_google_sheet_to_2D_array(sheet_id)
        periods, invalid = read_closures(rows, rooms_info)
        snapshot = dict(id=sheet_id, revision=revision, fetched=now, periods=periods)
        export_json_list_to_json_file(snapshot, closure_cache_path)
        closure_sync.update(revision=revision, fetched=now, retry=0)
        schedule_update_info['closure_periods'] = periods
        log({'room_master_off_download': True, 'invalid_rows': invalid})
    except Exception as error:
        closure_sync.update(attempt=revision, retry=now + 300)
        ServiceException('Room closures unavailable; retaining previous dates',
                         original_exception=error, severity=2)
#endregion

#region Generate condensed schedule for next n days
"""
If there was an update to either the weekly cycles or the overrides or midnight has passed.

Pipeline:
    - presence with overrides, based on:
        - weighted avearge of weekly cycle in 0/1 format and calculated presence patterns based on past n weeks
        - masked with overrides in temp format (mapped to 0/1)
    - temp, calculated from presence and Tmin/Tmax, replaced by explicit request temperatures
    - heating, calculated from temp by taking into account warming params for each room
    - condensed schedule, subtracting the no-presence offset with the existing minimum floor
      (an explicit request below Tmin lowers that floor to the requested temperature)
"""
def refresh_warming_params():
    """Fetch once at startup and once per sheet revision using the existing listener."""
    updates = update_node.last_known_state_of_node
    signal = updates.get('warming_params') if isinstance(updates, dict) else None
    revision = signal.get('revision') if isinstance(signal, dict) else None
    spreadsheet = heating_config.get('heating_control_config_id')
    # Capture the revision before I/O, so a newer edit cannot be acknowledged by mistake.
    key = (spreadsheet, revision)
    if key == warming_sync.get('key') and time.monotonic() < warming_sync['next_check']:
        return
    try:
        if not spreadsheet:
            raise ValueError('Missing heating config spreadsheet ID')
        rows = download_google_sheet_to_2D_array(spreadsheet, 'warming_params', unformatted=True)
        changed = update_warming_csv(os.path.join(get_project_root(), warming_csv_path), rows, rooms_info)
        warming_sync.update(key=key, next_check=time.monotonic() + 1800)
        log({'warming_params_download': True, 'warming_params_changed': changed})
    except Exception as error:
        # A fresh edit bypasses this retry delay, including corrections to invalid rows.
        warming_sync.update(key=key, next_check=time.monotonic() + 300)
        ServiceException('Could not update warming_params, retaining previous local parameters',
                         original_exception=error, severity=2)


def extract_warming_params():
    rows = load_csv_to_2D_array(warming_csv_path)
    return warming_parameters(rows, rooms_info)

def get_presence_patterns_with_weekly_cycle_weighted_average(room, day, hour):
    presence_prob = weekly_presence(weekly_baseline.config, room, int(day), int(hour))
    if rooms_info[room].get('presence_control', True) is False:
        return presence_prob
    patterns = load_json_to_dict(f'{export_path_prefix}config/scheduling/local_scheduling_files/occupancy.json')
    observed = patterns.get(room, {}).get(str(day), {}).get(str(hour))
    if observed is not None:
        threshold = float(heating_config[f'room_{room}_in_threshold'])
        weight = float(heating_config[f'room_{room}_weekly_cycle_weight'])
        presence_prob = max(0, min(1, weight * presence_prob +
            (1 - weight) * math.floor(observed / threshold)))
    return presence_prob
        
def generate_condensed_schedule(already_existing_presence_with_override = None, already_existing_schedule = None, for_how_many_days:int = 7, requested_temps=None, cycle_off_modes=None):
        """
        Adds presence effects to already existing or locally computed schedule to arrive at condensed schedule.
        """
        report('\nGENERATE CONDENSED SCHEDULE')
        success = False
        try:
            # A change in either direction invalidates the cached weekly baseline.
            request_only = {room: warming_params[room]['t_off'] for room in rooms_info
                            if int(heating_config.get(f'room_{room}_on', 0)) == -1}
            timed_off = closure_days(schedule_update_info.get('closure_periods', {}),
                                     generate_timepoint_info()['unix_day'], for_how_many_days,
                                     heating_config, warming_params)
            if (warming_params != schedule_update_info.get('warming_params') or
                    request_only != schedule_update_info.get('request_only') or
                    timed_off != schedule_update_info.get('timed_off')):
                schedule_update_info['update_needed'] = True
            if schedule_update_info['last_updated']:
                if schedule_update_info['last_updated'].day != datetime.now().day:
                    schedule_update_info['update_needed'] = True 
            if schedule_update_info['update_needed']:
                schedule_with_pres_with_o = generate_schedule(for_how_many_days, request_only, timed_off)
                schedule = schedule_with_pres_with_o['schedule']
                presence_with_override = schedule_with_pres_with_o['presence_with_override']
                requested_temps = schedule_with_pres_with_o['requested_temps']
                cycle_off_modes = schedule_with_pres_with_o['cycle_off_modes']
                schedule_update_info['warming_params'] = copy.deepcopy(warming_params)
                schedule_update_info['request_only'] = request_only
                schedule_update_info['timed_off'] = timed_off
                schedule_update_info['update_needed'] = False
                schedule_update_info['last_updated'] = datetime.now()
            else:
                schedule = already_existing_schedule
                presence_with_override = already_existing_presence_with_override
            
            condensed_schedule = presence_enforcer(presence_with_override, schedule, requested_temps,
                                                   cycle_off_modes, request_only, timed_off)
            
            success = True
            
            return {
                "presence_with_override":presence_with_override,
                "schedule":schedule, 
                "requested_temps":requested_temps,
                "cycle_off_modes":cycle_off_modes,
                "request_only":request_only,
                "timed_off":timed_off,
                "condensed_schedule":condensed_schedule
                }
        except ModuleException as e:
            ServiceException(f"Module error while trying to generate condensed schedule", original_exception=e, severity = 3)
        except Exception:
            ServiceException(f"Unexpected error while trying to generate condensed schedule", severity = 3)

        log({f"success_generating_condensed_schedule":success})

def generate_schedule(for_how_many_days: int, request_only=(), timed_off=None):
    def held(room, day):
        return room in request_only or str(day) in (timed_off or {}).get(room, {})

    success = False
    try:
        room_requests = read_request_rows(
            load_csv_to_2D_array(local_scheduling_files_relative_path + '/override_rooms.csv'), rooms_info)
        start_of_today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
        override_commands_for_rooms = []
        for command in room_requests:
            start = request_time(command['date'], command['hour_of_day'])
            end = start + request_duration(command['duration'])
            if end >= start_of_today:
                override_commands_for_rooms.append({**command, 'start': start, 'end': end})

        override_commands_for_cycles = cycle_off_requests(
            load_csv_to_2D_array(local_scheduling_files_relative_path + '/override_cycles.csv'))
    
        rooms_list = list(rooms_info.keys())

        # Calculate presence with override from presence patterns, weekly cycle and overrides #DEV
        presence_with_override = {}
        requested_temps = {}
        cycle_off_modes = {}
        for day_from_now in range(0,for_how_many_days):
            shifted_day = datetime.now() + timedelta(days=day_from_now)
            for hour_of_day in range(0,24):
                timepoint = datetime(
                        int(shifted_day.strftime("%Y")),
                        int(shifted_day.strftime("%m")),
                        int(shifted_day.strftime("%d")),
                        hour_of_day,
                        30
                        )
                timepoint_info = generate_timepoint_info(timepoint)
                for room in rooms_list:
                    # A master-off room can warm up only for an explicit form request.
                    set_temp = 0 if held(room, timepoint_info['unix_day']) else get_presence_patterns_with_weekly_cycle_weighted_average(
                        room, timepoint_info['day_of_week'], hour_of_day)
                    requested_temp = None
                    
                    # Check if there's a relevant room override, overwrite set temp if yes
                    relevant_room_overrides = [
                        command for command in override_commands_for_rooms
                        if command['room_id'] == room and command['start'] <= timepoint < command['end']
                    ]

                    relevant_room_overrides = sorted(relevant_room_overrides, key=lambda command: datetime_object_from_google_timestamp(command['google_timestamp']))

                    if 0<len(relevant_room_overrides): # if at least one valid override
                        requested_temp = request_temperature(relevant_room_overrides[-1]['on'])
                        # Keep presence metadata binary; apply the actual Celsius value below.
                        set_temp = int(requested_temp > warming_params[room]['t_min'])
                    
                    # Check if there's a relevant cycle-wide override, overwrite set temp if yes
                    cycle_mode = cycle_off_mode(override_commands_for_cycles, room_to_cycle(room), timepoint)
                    if cycle_mode is not None:
                        set_temp = 0 # set master off for room
                        if cycle_mode == 1:
                            requested_temp = None
                        update_nested_dict(cycle_off_modes, '/'.join([room, str(timepoint_info['unix_day']), str(hour_of_day)]), cycle_mode)
                    if requested_temp is not None:
                        update_nested_dict(requested_temps, '/'.join([room, str(timepoint_info['unix_day']), str(hour_of_day)]), requested_temp)
                    update_nested_dict(presence_with_override,'/'.join([room,str(timepoint_info['unix_day']),str(hour_of_day)]),set_temp)        

        # Calculate temp curves for rooms from presence and t_min, t_max
        temp = {}
        for room_num, days_presence in presence_with_override.items():
            temp[room_num] = {}
            for day,presence in days_presence.items():
                temp[room_num][day] = {}
                off = held(room_num, day)
                for hour, val in presence.items():
                    params = warming_params[room_num]
                    baseline = (params['t_off'] if off else
                                params['t_min'] + val * (params['t_max'] - params['t_min']))
                    temp[room_num][day][hour] = requested_temps.get(room_num, {}).get(day, {}).get(hour, baseline)
                    if hour in cycle_off_modes.get(room_num, {}).get(day, {}):
                        mode = cycle_off_modes[room_num][day][hour]
                        temp[room_num][day][hour] = params['t_off' if mode or off else 't_min']


        # Calculate warming curves for rooms from parameters
        warming = lambda t, T1, T2, tau: T2 + (T1 - T2) * math.exp(-t / tau)
        def clamp(x, low, high):
            return max(min(x, high), low)
        external_temp, external_temp_source = get_scheduling_external_temperature(
            get_project_root(), scrape_external_temperature,
        )
        report(f"Scheduling outdoor temperature: {external_temp} C ({external_temp_source}).")
        warming_curve =  {}
        time_constants = {}
        back_hour_num = 7
        for room_num in presence_with_override:
            params = warming_params[room_num]
            tau = params['a'] + params['b'] * external_temp
            if not math.isfinite(tau) or tau <= 0:
                # The fitted line can cross zero outside its useful temperature range.
                # Use this room's time constant at 0 C for both curves.
                tau = params['a']
                report(f'Room {room_num}: invalid warming time constant at {external_temp} C, using {tau} min.')
            time_constants[room_num] = tau
            warming_curve[room_num] = {
                h // 60 - back_hour_num:
                clamp(
                    warming(
                        h,
                        warming_params[room_num]['t_min'] * warming_params[room_num]['start_factor'],
                        warming_params[room_num]['t_max'] * warming_params[room_num]['end_factor'],
                        tau,
                    ),
                    warming_params[room_num]['t_min'],
                    warming_params[room_num]['t_max']
                )
                for h in range(0, back_hour_num * 60 + 1, 60)
                }


        # Calculate heating curves for rooms from warming curves and temp curves
        heating = copy.deepcopy(temp)
        for room_num, days_temp in heating.items():
            for day, temps in days_temp.items():
                off = held(room_num, day)
                for h in range(24):
                    set_temp = temps[str(h)]
                    # Reuse the same warming model for requests above the usual comfort temperature.
                    # The ordinary occupancy schedule retains its existing curve unchanged.
                    requested = requested_temps.get(room_num, {}).get(day, {}).get(str(h))
                    if off and (requested is None or
                            str(h) in cycle_off_modes.get(room_num, {}).get(day, {})):
                        continue
                    curve = warming_curve[room_num]
                    if requested is not None and requested > warming_params[room_num]['t_max']:
                        params = warming_params[room_num]
                        curve = {minute // 60 - back_hour_num: clamp(warming(minute,
                            params['t_min'] * params['start_factor'], requested * params['end_factor'],
                            time_constants[room_num]), params['t_min'], requested)
                            for minute in range(0, back_hour_num * 60 + 1, 60)}
                    warming_keys = list(curve)
                    warming_values = list(curve.values())
                    closest_on_warming = min(warming_values, key=lambda t: abs(t - set_temp))
                    this_hour_in_warming = warming_keys[warming_values.index(closest_on_warming)]
                    back_hours = back_hour_num + this_hour_in_warming
                    for b_h in range(1,back_hours+1):
                        warming_key = this_hour_in_warming - b_h
                        if h - b_h >=0:
                            # A later booking must not overwrite an earlier explicit
                            # request. Normal upward interpolation still joins them.
                            if off and str(h - b_h) in requested_temps[room_num][day]:
                                continue
                            heating[room_num][day][str(h - b_h)] = max(
                                    heating[room_num][day][str(h - b_h)],
                                    curve[warming_key]
                                )
                        
        # Calculate schedule by subtracting no presence offset
        no_presence_offset = float(heating_config["no_presence_offset"])
        schedule = copy.deepcopy(heating)
        for room_num, room_schedule_for_days in schedule.items():
            for day, room_schedule in room_schedule_for_days.items():
                off = held(room_num, day)
                for h, set_temp in room_schedule.items():
                    if off and set_temp == warming_params[room_num]['t_off']:
                        continue  # The off temperature itself has no absence setback.
                    enforce_no_presence = int(
                        isinstance(rooms_info[room_num]['pres'], str)
                        and rooms_info[room_num].get('presence_control', True))
                    schedule[room_num][day][h] = round(clamp(
                        schedule[room_num][day][h] - no_presence_offset * enforce_no_presence,
                        min(warming_params[room_num]['t_min'], set_temp),
                        max(warming_params[room_num]['t_max'], set_temp)
                    ),1)
                    if h in cycle_off_modes.get(room_num, {}).get(day, {}):
                        mode = cycle_off_modes[room_num][day][h]
                        schedule[room_num][day][h] = warming_params[room_num]['t_off' if mode or off else 't_min']

        report('Successfully generated schedule.')
        success = True
        return {'presence_with_override':presence_with_override,'schedule':schedule,
                'requested_temps':requested_temps, 'cycle_off_modes':cycle_off_modes}
    except ModuleException as e:
        ServiceException(f"Module error while trying to generate schedule", original_exception=e, severity = 3)
    except Exception:
        ServiceException(f"Unexpected error while trying to generate schedule", severity = 3)

    log({f"success_generating_schedule":success})

def presence_enforcer(presence_with_override, schedule, requested_temps=None, cycle_off_modes=None,
                      request_only=(), timed_off=None):
    success = False
    condensed_schedule = copy.deepcopy(schedule)
    try:
        # Calculate condensed schedule by enforcing presence effects
        no_presence_offset = float(heating_config["no_presence_offset"])
        heating_window = int(heating_config["heating_window"])
        rooms_occupancy = get_rooms_occupancy(minutes = range(-heating_window,1))
        rooms_aggregate_occupancy_past_n_minutes = {}
        for room, states in transpose_dict(rooms_occupancy).items():
            if True in list(states.values()):
                rooms_aggregate_occupancy_past_n_minutes[room] = True
            elif None in list(states.values()):
                rooms_aggregate_occupancy_past_n_minutes[room] = None
            else:
                rooms_aggregate_occupancy_past_n_minutes[room] = False
        timepoint_info = generate_timepoint_info()
        day = str(timepoint_info['unix_day'])
        h = timepoint_info['hour_of_day']      
        
        for room_num, state in rooms_aggregate_occupancy_past_n_minutes.items():
            if (room_num in condensed_schedule and state
                    and rooms_info[room_num].get('presence_control', True)):
                requested = (requested_temps or {}).get(room_num, {}).get(day, {}).get(str(int(h)))
                if requested is not None:
                    condensed_schedule[room_num][day][str(int(h))] = requested
                elif room_num not in request_only and day not in (timed_off or {}).get(room_num, {}):
                    condensed_schedule[room_num][day][str(int(h))] = warming_params[room_num]['t_max']

        # Strong holds ignore presence; soft holds keep the presence-restored current hour.
        for room, days in (cycle_off_modes or {}).items():
            for day, hours in days.items():
                for hour, mode in hours.items():
                    if mode == 1:
                        condensed_schedule[room][day][hour] = warming_params[room]['t_off']

        report('Successfully generated schedule.')
        success = True
    except ModuleException as e:
        ServiceException(f"Module error while trying to generate schedule", original_exception=e, severity = 3)
    except Exception:
        ServiceException(f"Unexpected error while trying to generate schedule", severity = 3)
    log({f"success_generating_condensed_schedule":success})
    return condensed_schedule

#endregion

#region Export condensed schedule locally
def export_condensed_schedule_locally(condensed_schedule:dict, request_only, timed_off=None):
    report('\nEXPORT CONDENSED SCHEDULE')
    success = False
    try:
        # Tag only schedules computed without automatic heat. Keep the tag in
        # the same local snapshot as its targets and out of the Firebase chart.
        local = dict(condensed_schedule)
        for room, off in request_only.items():
            local[room] = dict(local[room], _request_only_t_off=off)
        for room, days in (timed_off or {}).items():
            local[room] = dict(local[room], _timed_room_off=days)
        # The controller can be reading while we publish. The project's atomic
        # JSON writer accepts mappings as well as arrays.
        export_json_list_to_json_file(local, f'{export_path_prefix}config/scheduling/condensed_schedule.json')
        success = True
        report("Successfully exported condensed schedule.")
    except ModuleException as e:
        ServiceException(f"Module error while trying to export condensed schedule locally", original_exception=e, severity = 3)
    except Exception:
        ServiceException(f"Unexpected error while trying to export condensed schedule locally", severity = 3)

    log({f"success_export_condensed_schedule_locally":success})
#endregion

#region Update condensed schedule on Firebase
def update_condensed_schedule_on_firebase(condensed_schedule:dict):
    report('\nUPDATE CONDENSED SCHEDULE ON FIREBASE')
    success = False
    try:
        schedule_node.write(condensed_schedule,'condensed_schedule')
        schedule_node.write({'last_updated':timestamp()},'')
        success = True
        report("Successfully updated condensed schedule on Firebase.")
    except ModuleException as e:
        ServiceException(f"Module error while trying to update condensed schedule to Firebase", original_exception=e, severity = 2)
    except Exception:
        ServiceException(f"Unexpected error while trying to update condensed schedule to Firebase", severity = 2)

    log({f"success_update_condensed_schedule_to_firebase":success})
#endregion

#region Update valid requests on Firebase
def update_valid_requests_on_firebase():
    report('\nUPDATE REQUEST LIST ON FIREBASE')
    success = False
    try:
        def keep_latest_entries(entries):
            """Helper."""
            latest_by_time = {}

            for entry in entries:
                time_val = entry["time"]
                current_ts = datetime.strptime(entry["timestamp"], "%Y-%m-%d-%H-%M-%S")
                
                if time_val not in latest_by_time:
                    latest_by_time[time_val] = entry
                else:
                    stored_ts = datetime.strptime(latest_by_time[time_val]["timestamp"], "%Y-%m-%d-%H-%M-%S")
                    if current_ts > stored_ts:
                        latest_by_time[time_val] = entry

            return list(latest_by_time.values())
       
        log_file_path_1 = f"{export_path_prefix}config/scheduling/local_scheduling_files/override_rooms.csv"
        action_string = f'updating daily room overrides on Firebase'

        rooms_info = get_rooms_info()

        digestion_day = datetime.now()
        loaded_log_1 = request_marker_rows(load_csv_to_2D_array(log_file_path_1), rooms_info)
        
        request_lists = {}
        for room, info in rooms_info.items():
            request_lists_for_room = []
            for raw_entry in loaded_log_1:
                if str(room) == raw_entry[1]:
                    request_datetime = datetime.strptime(raw_entry[0], "%d/%m/%Y %H:%M:%S")
                    request_timestamp = request_datetime.strftime(settings['timestamp_format'])
                    time_datetime = request_time(raw_entry[2], raw_entry[3])
                    if time_datetime.date() == digestion_day.date():
                        time_timestamp = time_datetime.strftime(settings['timestamp_format'])
                        formatted_request = {
                            'timestamp': request_timestamp,
                            'time': time_timestamp,
                            'duration': raw_entry[4],
                            'set_temp': request_temperature(raw_entry[5])
                        }
                        request_lists_for_room.append(formatted_request)
            request_lists[room] = keep_latest_entries(request_lists_for_room)
        
        schedule_node.write(request_lists,'request_lists')

        report(f"Done: {action_string}.",verbose=True)
        success = True
    except ModuleException as e:
        ServiceException(f"Module error while {action_string}.", original_exception=e, severity = 2)
    except Exception:
        ServiceException(f"Module error while {action_string}.", severity = 2)

    # Log execution
    log({f"success {action_string}":success})
#endregion

if __name__ == "__main__":
    settings['dev'] = False
    if settings['dev']:
        settings['verbosity'] = True
        settings['log'] = False

    while True:
        updated_heating_config = update_local_heating_control_config()
        if updated_heating_config:
            heating_config = updated_heating_config
        refresh_local_room_inputs()
        refresh_warming_params()
        warming_params = extract_warming_params()
        check_scheduling_files_expiry(6) # Refresh files older than 6 hours, no matter what
        update_local_scheduling_files()
        refresh_room_closures()
        pres_with_o_schedule_and_condensed_schedule = generate_condensed_schedule(presence_with_override, schedule, 7, requested_temps, cycle_off_modes) # Generate condensed schedule for the following week
        requested_temps = pres_with_o_schedule_and_condensed_schedule['requested_temps']
        cycle_off_modes = pres_with_o_schedule_and_condensed_schedule['cycle_off_modes']
        presence_with_override = pres_with_o_schedule_and_condensed_schedule['presence_with_override'] # No current presence effects
        schedule = pres_with_o_schedule_and_condensed_schedule['schedule'] # No current presence effects
        condensed_schedule = pres_with_o_schedule_and_condensed_schedule['condensed_schedule'] # Current presence effects added
        if condensed_schedule:
            export_condensed_schedule_locally(condensed_schedule,
                                             pres_with_o_schedule_and_condensed_schedule['request_only'],
                                             pres_with_o_schedule_and_condensed_schedule['timed_off'])
            update_condensed_schedule_on_firebase(condensed_schedule)
            update_valid_requests_on_firebase()
        if settings['dev']:
            exit()
        else:
            report('\nSLEEPING FOR 10 SECS')
            time.sleep(10)
        if time.time() - startup_time >= 1*1800:
            exit()
