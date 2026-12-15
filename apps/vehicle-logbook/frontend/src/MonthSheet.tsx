import { Fragment, useCallback, useEffect, useState, type FocusEvent, type KeyboardEvent } from 'react';
import { Alert, Button, CircularProgress, IconButton, Tooltip, useMediaQuery } from '@mui/material';
import { api, errorText, fmt, shortDate, type Entry } from './api';
import { Icon } from './icons';

/** Vyplniť mesiac ako Excel: deň po dni, pevné čísla (zadané) so zámkom, voľné dni dopočíta až Prepočítať pri úseku. */
type Day = { day: string; weekend: boolean; holiday: boolean; rows: Entry[]; end_odo: number; reading: number | null; locked: boolean; future: boolean };
type Section = { first: string; last: string; start_odo: number; start_day: string; end_odo: number | null; budget?: number;
  fixed_km: number; planned_km: number; free_days: number; open: boolean; problem: string | null; recalc: boolean };
type Sheet = { days: Day[]; sections: Section[]; destinations: { name: string; km: number | null }[]; city_limit: number };
type Op = { action: string; id?: number; day?: string; destination?: string; km?: number | null; odo?: number | null; fuel?: number; before?: boolean };

const WEEKDAY = ['po', 'ut', 'st', 'št', 'pi', 'so', 'ne'];
const weekday = (iso: string) => WEEKDAY[(new Date(iso + 'T12:00:00Z').getUTCDay() + 6) % 7];
const commitOnEnter = (event: KeyboardEvent<HTMLInputElement>) => { if (event.key === 'Enter') event.currentTarget.blur(); };

export function MonthSheet({ path, year, month, refresh, closed, onFuel, onNotice }: {
  path: string; year: number; month: number; refresh: number; closed: boolean;
  onFuel: (day: string, row: Entry | undefined, after: () => Promise<void>) => void; onNotice: (text: string) => void }) {
  const [sheet, setSheet] = useState<Sheet>();
  const [problem, setProblem] = useState('');
  const [busy, setBusy] = useState(false);
  const [adding, setAdding] = useState<string>();   // deň, kam sa pridáva ďalšia jazda
  const [drag, setDrag] = useState<{ day: string; from: number }>();   // ťahaná jazda (index v riadkoch dňa)
  const [hint, setHint] = useState<{ day: string; index: number; below: boolean }>();
  const narrow = useMediaQuery('(max-width:700px)');   // na mobile sú stĺpce Typ, Tach. začiatok, Nádrž a l/100 skryté
  const span = narrow ? 2 : 4;   // Cieľ … km
  const load = useCallback(async () => {
    try { setSheet((await api.get(path + '/month', { params: { year, month } })).data); }
    catch (error) { setProblem(errorText(error)); }
  }, [path, year, month]);
  useEffect(() => { setSheet(undefined); void load(); }, [load, refresh]);

  async function run(op: Op, message?: string) {
    setBusy(true); setProblem('');
    try { await api.post(path + '/month', op); setAdding(undefined); await load(); if (message) onNotice(message); }
    catch (error) { setProblem(errorText(error)); await load(); }
    finally { setBusy(false); }
  }
  const refill = (day: string) => run({ action: 'refill', day });
  /** Jazda pustená medzi riadky dňa (`slot` = pred riadkom s týmto indexom): prechod cez tankovanie s tachometrom ju presunie pred / za neho. */
  function drop(day: Day, from: number, slot: number) {
    const down = slot > from;
    const crossed = (down ? day.rows.slice(from + 1, slot) : day.rows.slice(slot, from)).filter(r => r.type === 'fuel' && r.odo != null);
    const target = down ? crossed[crossed.length - 1] : crossed[0];
    if (target) void run({ action: 'move', id: Number(day.rows[from].id), day: day.day, fuel: Number(target.id), before: !down });
  }

  if (!sheet) return problem ? <Alert severity="error">{problem}</Alert> : <div className="spinner"><CircularProgress size={30} /></div>;
  const options = <datalist id="sheet-places">{sheet.destinations.map(d => <option key={d.name} value={d.name}>{d.km ? d.km + ' km' : ''}</option>)}</datalist>;
  // úsek končí tankovaním s tachometrom alebo odčítaným tachometrom: jeho výsledok je riadok hneď pod ním
  const endsAt = (day: Day, row?: Entry) => sheet.sections.find(s => !s.open && s.last === day.day && s.end_odo != null
    && (row ? row.type === 'fuel' && Number(row.odo) === s.end_odo : day.reading === s.end_odo));
  const lastDay = sheet.days[sheet.days.length - 1].day;
  const trailing = sheet.sections.filter(s => s.open || s.last > lastDay);
  const trips = sheet.days.flatMap(d => d.rows.filter(r => r.type === 'trip'));
  const total = trips.reduce((sum, r) => sum + Number(r.distance), 0);

  function tripInputs(day: Day, row?: Entry) {
    const locked = closed || day.locked || day.future;
    const fixed = row && !row.estimated;
    const shown = row ? String(row.distance) : day.holiday ? '0' : '';   // deň „bez jazdy“ ukazuje 0, prepísaním sa jazda pridá
    const save = (destination: string, km: string) => {
      const kmChanged = km !== shown;
      if (row && destination === String(row.destination ?? '') && !kmChanged) return;
      if (!row && !destination && (!km || !kmChanged)) { setAdding(undefined); return; }
      // nový cieľ pri odhade: km podľa cieľa; zmenené km sa zamknú
      const length = kmChanged ? (km ? Number(km) : null) : row && !row.estimated ? Number(row.distance) : null;
      void run({ action: 'trip', id: row?.id, day: day.day, destination, km: length });
    };
    // cieľ a km sa uložia spolu, až keď kurzor opustí obe polia jazdy (inak by sa km počas ukladania cieľa stratili)
    const commit = (event: FocusEvent<HTMLInputElement>) => {
      const tr = event.currentTarget.closest('tr'), next = event.relatedTarget;
      if (tr && next instanceof HTMLInputElement && tr.contains(next) && ['Cieľ', 'Km'].includes(next.getAttribute('aria-label') ?? '')) return;
      const field = (label: string) => tr?.querySelector<HTMLInputElement>(`input[aria-label="${label}"]`)?.value.trim() ?? '';
      save(field('Cieľ'), field('Km'));
    };
    return <>
      <td><input className="cell" list="sheet-places" disabled={locked || busy} defaultValue={String(row?.destination ?? '')} autoFocus={!row && adding === day.day}
        placeholder={row || locked ? '' : day.holiday ? 'bez jazdy' : 'Mesto'} aria-label="Cieľ" onKeyDown={commitOnEnter} onBlur={commit} /></td>
      <td className="wide-only">{row ? String(row.category) : ''}</td>
      <td className="num wide-only">{row ? fmt(row.start_odo, 0) : ''}</td>
      <td className="num"><span className="cell-wrap">
        <input className={'cell num' + (fixed ? ' fixed' : row ? ' estimate' : '')} type="number" min={0} disabled={locked || busy} aria-label="Km"
          defaultValue={shown} onKeyDown={commitOnEnter} onBlur={commit} />
        {fixed ? <Tooltip title="Zadané km (pevné). Prepočítať ich nemení. 0 km = v ten deň nejazdil."><span className="lock"><Icon name="lock" size={13} /></span></Tooltip>
          : row ? <Tooltip title="Odhad: km dopočítalo Prepočítať. Prepísaním ich zamknete, 0 km = nejazdil."><span className="lock open">≈</span></Tooltip> : <span className="lock" />}
      </span></td>
    </>;
  }

  /** Koľko km jázd chýba pred tankovaním: s tachometrom presne podľa úseku, bez neho odhad z litrov a normy. */
  function fuelNeed(row: Entry, section?: Section) {
    const exact = row.odo != null && section?.budget != null && section.budget >= 0;
    if (!exact && row.needed_km == null) return null;
    const total = exact ? section.budget! : Number(row.needed_km);
    const missing = exact ? section.budget! - section.planned_km : Number(row.missing_km);
    const title = exact ? `Podľa tachometra je od ${shortDate(section.start_day)} (${fmt(section.start_odo, 0)} km) po toto tankovanie ${fmt(total, 0)} km, v jazdách ${fmt(section.planned_km, 0)} km.`
      : `Odhad: natankované litre stačia podľa normy na ${fmt(total, 0)} km jázd od minulého tankovania. Presne to bude po zadaní tachometra.`;
    return <Tooltip title={title}><span className={'fuel-need' + (missing > 0 ? ' short' : '')}>{exact ? 'podľa tach. ' : '≈ '}{fmt(total, 0)} km · {missing > 0
      ? <>chýba <b>{fmt(missing, 0)} km</b></> : missing < 0 ? <>o {fmt(-missing, 0)} km viac</> : 'sedí'}</span></Tooltip>;
  }

  function dayRows(day: Day) {
    const locked = closed || day.locked || day.future;
    const tripRows = day.rows.filter(r => r.type === 'trip');
    const lines: (Entry | undefined)[] = day.rows.length ? [...day.rows] : [undefined];
    const off = day.weekend || day.holiday;
    if (adding === day.day && day.rows.length) lines.push(undefined);   // prázdny deň: pridáva sa do jeho prvého riadku
    const movable = !locked && !busy && day.rows.some(r => r.type === 'fuel' && r.odo != null);   // jazdy sa dajú ťahať okolo tankovania
    const target = drag?.day === day.day;
    return lines.map((row, index) => {
      const last = index === lines.length - 1;
      const fuel = row?.type === 'fuel';
      const closing = fuel ? endsAt(day, row) : last ? endsAt(day) : undefined;
      // kľúč s km a cieľom: po prepočte sa pole ukáže s novou hodnotou
      return <Fragment key={day.day + '-' + (row ? `${String(row.type)}${String(row.id)}:${String(row.distance)}:${String(row.destination)}:${String(row.odo)}` : 'new' + index + (day.holiday ? 'h' : ''))}><tr className={(off ? 'off ' : '') + (fuel ? 'refuel-row' : '') + (index === 0 ? ' day-start' : '')
          + (target && hint?.day === day.day && hint.index === index ? (hint.below ? ' drop-below' : ' drop-above') : '')}
        onDragOver={target ? e => { e.preventDefault(); const box = e.currentTarget.getBoundingClientRect();
          const below = e.clientY > box.top + box.height / 2; if (hint?.index !== index || hint.below !== below || hint.day !== day.day) setHint({ day: day.day, index, below }); } : undefined}
        onDrop={target ? e => { e.preventDefault(); if (drag && hint) drop(day, drag.from, Math.min(hint.index + (hint.below ? 1 : 0), day.rows.length)); setDrag(undefined); setHint(undefined); } : undefined}>
        <td className="date">{index === 0 && <><b>{shortDate(day.day)}</b> <span className="muted">{weekday(day.day)}</span></>}
          {movable && row?.type === 'trip' && <Tooltip title="Potiahnite nad alebo pod tankovanie"><span className="drag-handle" draggable aria-label="Presunúť jazdu"
            onDragStart={e => { e.dataTransfer.effectAllowed = 'move'; e.dataTransfer.setData('text/plain', String(row.id));
              const tr = e.currentTarget.closest('tr'); if (tr) e.dataTransfer.setDragImage(tr, 20, 17); setDrag({ day: day.day, from: index }); }}
            onDragEnd={() => { setDrag(undefined); setHint(undefined); }}><Icon name="sort" size={14} /></span></Tooltip>}</td>
        {fuel ? <>
          <td colSpan={span} className="fuel-cell"><button type="button" className="link" disabled={locked} onClick={() => onFuel(day.day, row, () => refill(day.day))}>
            <Icon name="fuel" size={14} /> Tankovanie {fmt(row.purchased)} l{row.station ? ' · ' + String(row.station) : ''}{row.clock ? ' · ' + String(row.clock).slice(0, 5) : ''}</button>
            <span className="fuel-odo">tach. <input className={'cell num' + (row.odo != null ? ' fixed' : '')} type="number" min={0} disabled={locked || busy}
              aria-label="Tachometer pri tankovaní" key={`f${String(row.id)}:${String(row.odo)}`} defaultValue={row.odo != null ? String(row.odo) : ''} placeholder="—"
              onKeyDown={commitOnEnter} onBlur={e => { const value = e.target.value; if (value !== (row.odo != null ? String(row.odo) : ''))
                void run({ action: 'fuelodo', id: Number(row.id), day: day.day, odo: value ? Number(value) : null }); }} />
              {row.odo != null && <Tooltip title="Tachometer z bločku: pevný bod úseku."><span className="lock"><Icon name="lock" size={13} /></span></Tooltip>}</span>
            {fuelNeed(row, closing)}</td>
        </> : !row && day.weekend && adding !== day.day ? <td colSpan={span} className="muted">{day.holiday ? 'bez jazdy' : ''}</td>
          : tripInputs(day, row)}
        <td className="num">{!last ? (row && !fuel ? fmt(row.end_odo, 0) : '') : <span className="cell-wrap">
          <input className={'cell num' + (day.reading != null ? ' fixed' : '')} type="number" disabled={locked || busy} aria-label="Tachometer na konci dňa"
            key={day.day + ':' + day.end_odo + ':' + day.reading} defaultValue={day.reading ?? ''} placeholder={fmt(day.end_odo, 0)} onKeyDown={commitOnEnter}
            onBlur={e => { const value = e.target.value; if (value !== String(day.reading ?? '')) void run({ action: 'reading', day: day.day, odo: value ? Number(value) : null }); }} />
          {day.reading != null ? <Tooltip title="Odčítaný tachometer (pevný). Vymazaním ho uvoľníte."><span className="lock"><Icon name="lock" size={13} /></span></Tooltip> : <span className="lock" />}
        </span>}</td>
        <td className="num wide-only">{row ? fmt(row.end_liters, 1) : ''}</td>
        <td className="num wide-only">{row?.per100 != null ? (row.per100_estimate ? '≈ ' : '') + fmt(row.per100, 1) : ''}</td>
        <td className="actions-cell">{row && row.warnings.length > 0 && <Tooltip title={row.warnings.join(' ')}><span className="row-warn"><Icon name="alert" size={16} /></span></Tooltip>}
          {!locked && <>
          {row && !fuel && <Tooltip title="Zmazať jazdu (ostatné jazdy si km nechajú)"><IconButton size="small" disabled={busy} aria-label="Zmazať jazdu"
            onClick={() => void run({ action: 'delete', id: row.id, day: day.day })}><Icon name="trash" size={15} /></IconButton></Tooltip>}
          {last && <>
            <Tooltip title="Ďalšia jazda v tento deň"><IconButton size="small" disabled={busy} aria-label="Pridať jazdu" onClick={() => setAdding(day.day)}><Icon name="plus" size={15} /></IconButton></Tooltip>
            <Tooltip title="Tankovanie v tento deň"><IconButton size="small" disabled={busy} aria-label="Pridať tankovanie" onClick={() => onFuel(day.day, undefined, () => refill(day.day))}><Icon name="fuel" size={15} /></IconButton></Tooltip>
            {!day.weekend && !tripRows.some(r => !r.estimated) && <Tooltip title={day.holiday ? 'Zrušiť „bez jazdy“' : 'Bez jazdy (ako sviatok v Exceli)'}>
              <IconButton size="small" disabled={busy} aria-label="Bez jazdy" className={day.holiday ? 'on' : ''}
                onClick={() => void run({ action: 'dayoff', day: day.day })}><Icon name="check" size={15} /></IconButton></Tooltip>}
          </>}
        </>}</td>
      </tr>{closing && sectionRow(closing)}</Fragment>;
    });
  }

  /** Medzisúčet úseku ako v Exceli: od predošlého tachometra po tento (riadok pod tankovaním / odčítaním). */
  function sectionRow(section: Section, below = true) {
    const state = section.problem ? 'bad' : section.open ? 'open' : 'ok';
    const from = `od ${shortDate(section.start_day)} (${fmt(section.start_odo, 0)} km)`;
    return <tr key={'s' + section.first + section.start_odo} className={'section-row ' + state}><td colSpan={narrow ? 5 : 9}>
      <div className="section-line">
        <span className={'pill ' + state}>{state === 'ok' ? <><Icon name="check" size={13} /> sedí</> : state === 'bad' ? <><Icon name="alert" size={13} /> nesedí</> : 'chýba tachometer'}</span>
        {section.open
          ? <span>Jazdy {from} ďalej zatiaľ nemajú koncový tachometer. Zadajte ho pri tankovaní alebo na konci dňa, alebo ich odhadnite ako v Exceli.</span>
          : <span>{below ? <>{'↑ '}Úsek {from} po tento tachometer</> : <>Úsek {from} pokračuje do {shortDate(section.last)} ({fmt(section.end_odo, 0)} km)</>}:
            {' '}<b>{fmt(section.budget, 0)} km</b> podľa tachometra, v jazdách <b>{fmt(section.planned_km, 0)} km</b></span>}
        {!closed && <span className="section-actions">
          {section.open ? <Button size="small" disabled={busy} onClick={() => void run({ action: 'estimate' }, 'Voľné dni do dneška sú odhadnuté.')}>Odhadnúť do dnes</Button>
            : section.recalc && <Button size="small" disabled={busy} onClick={() => void run({ action: 'recalc', day: section.last, odo: section.end_odo },
              section.problem ? 'Úsek je prepočítaný.' : 'Voľné dni v úseku sú rozdelené nanovo.')}>Prepočítať</Button>}
        </span>}
      </div>
      {section.problem && <div className="section-problem">{section.problem}</div>}
    </td></tr>;
  }

  return <div className="month-sheet">
    {options}
    {problem && <Alert severity="error" onClose={() => setProblem('')}>{problem}</Alert>}
    <div className="sheet-legend">
      <span><span className="lock"><Icon name="lock" size={12} /></span> zadané, ostane</span>
      <span><span className="lock open">≈</span> dopočítané</span>
      <span className="key refuel">tankovanie</span>
      <span className="key bad">treba opraviť</span>
      <span className="row-warn"><Icon name="alert" size={14} /></span><span>upozornenie</span>
      <span>0 km = nejazdil</span>
      <span className="sheet-total">Spolu <b>{fmt(total, 0)} km</b></span>
    </div>
    <div className="sheet-scroll"><table className="sheet">
      <thead><tr><th>Dátum</th><th>Cieľ</th><th className="wide-only">Typ</th><th className="num wide-only">Tach. začiatok</th><th className="num">km</th>
        <th className="num">{narrow ? 'Tach.' : 'Tach. koniec dňa'}</th><th className="num wide-only">Nádrž l</th><th className="num wide-only">l/100 km</th><th /></tr></thead>
      <tbody>{sheet.days.map(day => <Fragment key={day.day}>{dayRows(day)}</Fragment>)}
        {trailing.map(section => sectionRow(section, false))}</tbody>
    </table></div>
  </div>;
}
