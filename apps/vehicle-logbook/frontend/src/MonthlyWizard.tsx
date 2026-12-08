import { useEffect, useRef, useState, type FormEvent, type ReactNode } from 'react';
import {
  Alert, Autocomplete, Button, Checkbox, Chip, CircularProgress, Dialog, DialogActions, DialogContent, DialogTitle, IconButton, MenuItem,
  FormControlLabel, Paper, Switch, Tab, Tabs, TextField, Tooltip, useMediaQuery,
} from '@mui/material';
import { DndContext, MouseSensor, TouchSensor, closestCenter, useSensor, useSensors, type DragEndEvent } from '@dnd-kit/core';
import { SortableContext, arrayMove, useSortable, verticalListSortingStrategy } from '@dnd-kit/sortable';
import { CSS } from '@dnd-kit/utilities';
import { api, dateLabel, errorText, fmt, monthName, plural, refuels, shortDate, type Row } from './api';

type FileItem = { id:string; name:string; mime:string; size:number; status:'pending'|'done'|'error'; error:string|null; url:string };
type Receipt = { id:string; file_id:string|null; day:string|null; station:string; liters:string|null; gross:string|null;
  currency:string; odo:number|null; duplicate:string|null; duplicate_ok:boolean; missing:string[]; unreadable:string[] };
type Trip = { id:string; day:string; destination:string; category:string; distance:number;
  start_odo:number; end_odo:number; day_confirmed:boolean; km_confirmed:boolean; warning:string|null };
type SavedTrip = { key:string; day:string; destination:string; distance:number; start_odo:number; end_odo:number };
type SavedFuel = { key:string; id:number; day:string; station:string; liters:string; gross:string; note:string; odo:number|null;
  vat:string; clock:string; measured:string|null };
type Message = { role:'user'|'assistant'|'error'; text:string; changed:string[] };
type Day = { day:string; holiday:boolean; weekend:boolean; before_start:boolean; after_reading:boolean };
type Draft = { id:string; status:'draft'|'saved'; version:number; month:string; error:string|null;
  start_odo:number|null; end_odo:number|null; end_day:string|null; closing:{ day:string; odo:number|null; estimated:boolean }; days:Day[]; expected_start:number; distance:number|null; planned:number;
  files:FileItem[]; receipts:Receipt[]; receipt_problems:string[]; trips:Trip[];
  problems:string[]; messages:Message[]; highlight:string[]; destinations:{ name:string; km:number|null }[];
  can_approve:boolean; origin:string; replace_existing:boolean;
  next_trip:{ day:string; destination:string; start_odo:number; end_odo:number; can_shorten:boolean; on:boolean }|null;
  existing:{replaceable:number; manual:number; km:number; manual_km:number};
  saved:{km:number; trips:SavedTrip[]; fuels:SavedFuel[]};
  tank:{opening:string; purchased:string; closing:string; planned:boolean; days:Record<string,string>; warnings:string[];
    rows:Record<string,{before:string; after:string; used:string|null; per100?:string|null; km?:number; burned?:string; window?:string; estimate?:boolean;
      norm_km?:number; gap?:number; status?:'ok'|'low'|'high'; hint?:string|null}>; order:string[]}|null;
  assistant:{configured:boolean; model:string}; limits:{file_mb:number; files:number; message:number; types:string[]} };
type Operation = Record<string, string | number | boolean | string[] | null | undefined> & { action:string };

/** Riadok dňa, ktorý sa dá potiahnuť (myšou alebo podržaním prsta) na iné miesto v poradí. */
function SortRow({ id, disabled, children }: { id:string; disabled:boolean; children:ReactNode }) {
  // a row that cannot move (refuel with an odometer, trip in the logbook) still takes drops: a trip can go before it
  const { setNodeRef, listeners, transform, transition, isDragging } = useSortable({ id, disabled: { draggable: disabled, droppable: false } });
  return <div ref={setNodeRef} id={'md-' + id} style={{ transform: CSS.Transform.toString(transform), transition }}
    className={'md-sort' + (disabled ? '' : ' movable') + (isDragging ? ' dragging' : '')}
    title={disabled ? undefined : 'Potiahnutím zmeníte poradie v rámci dňa'} {...(disabled ? {} : listeners)}>{children}</div>;
}

const receiptLabels: Record<string,string> = { day:'dátum', liters:'litre', gross:'suma', currency:'mena', station:'stanica', odo:'tachometer' };

/** Editable field in the row dialog: saves on blur or Enter, shows the server value otherwise. */
function Cell({ value, onSave, type='text', error, label, disabled, select, children, helper, onType }:
  { value:string|number|null|undefined; onSave:(text:string)=>void; type?:string; error?:boolean; label:string;
    disabled?:boolean; select?:boolean; children?:ReactNode; helper?:string; onType?:(text:string)=>void }) {
  const current = value == null ? '' : String(value);
  const [text, setText] = useState(current);
  useEffect(() => setText(current), [current]);
  const commit = (next = text) => { if (next.trim() !== current) onSave(next.trim()); };
  return <TextField size="small" fullWidth type={type} value={text} error={error} disabled={disabled} select={select}
    label={label} helperText={helper} placeholder={error ? 'doplniť' : ''}
    slotProps={{ htmlInput: { step: 'any' }, inputLabel: type === 'date' ? { shrink: true } : undefined }}
    onChange={event => { setText(event.target.value); onType?.(event.target.value); if (select) commit(event.target.value); }}
    onBlur={() => { if (!select) commit(); }}
    onKeyDown={event => { if (event.key === 'Enter') (event.target as HTMLInputElement).blur(); }}>{children}</TextField>;
}

const NO_DESTINATION = 'Doplňte cieľ';   // cieľ novej jazdy pridanej cez „+“ (assistant.NO_DESTINATION)

/** Jazda upravovaná priamo v riadku: cieľ zo zoznamu alebo vlastný, km; Enter uloží, Esc zruší, odchod z riadku uloží. */
function TripLine({ trip, destinations, cityLimit, rest, onSave, onCancel, onDelete, onMore }: {
  trip:Trip; destinations:{ name:string; km:number|null }[]; cityLimit:number; rest:number|null; onSave:(destination:string, km:string)=>void;
  onCancel:()=>void; onDelete:()=>void; onMore:(destination:string, km:string)=>void }) {
  const [destination, setDestination] = useState(trip.destination === NO_DESTINATION ? '' : trip.destination);   // text v poli
  const [picked, setPicked] = useState<string | null>(destination || null);   // vybraný cieľ – Enter po napísaní ho mení, a tak doplní km
  const [km, setKm] = useState(trip.km_confirmed ? String(trip.distance) : '');
  const kmInput = useRef<HTMLInputElement>(null);
  const box = useRef<HTMLDivElement>(null);
  // po otvorení riadok do stredu obrazovky, aby bolo vidno, čo sa píše (aj keď sa stránka medzitým prekreslila)
  useEffect(() => {
    box.current?.querySelector('input')?.focus({ preventScroll: true });
    const timer = setTimeout(() => box.current?.scrollIntoView({ block: 'center' }), 50);
    return () => clearTimeout(timer);
  }, []);
  const done = useRef(false);   // Enter/Esc už riadok zavreli – blur pri odpojení nesmie ukladať znova
  const finish = (work: () => void) => { if (!done.current) { done.current = true; work(); } };
  const names = ['Mesto', ...destinations.map(item => item.name).filter(name => name.toLowerCase() !== 'mesto')];
  const pick = (value: string | null) => {
    const name = (value ?? '').trim();
    setPicked(name || null); setDestination(name);
    const known = destinations.find(item => item.name === name)?.km;
    // posledná jazda mesiaca dostane zvyšok do tachometra na konci (ak nepresahuje limit), inak náhodné km po meste
    if (isCity(name)) setKm(rest != null && rest >= 1 && rest <= cityLimit ? String(rest) : cityKm(cityLimit));
    else if (known) setKm(String(known));
    setTimeout(() => kmInput.current?.select());
  };
  // capture: Autocomplete by Esc iba zavrel zoznam a ďalej udalosť nepustí
  return <div ref={box} className="md-item trip editing" onKeyDownCapture={event => { if (event.key === 'Escape') { event.stopPropagation(); finish(onCancel); } }}
    onBlur={event => { if (!event.currentTarget.contains(event.relatedTarget as Node)) finish(() => onSave(destination, km)); }}>
    <Autocomplete freeSolo autoSelect openOnFocus options={names} value={picked} inputValue={destination} sx={{ flex: '1 1 180px', minWidth: 0 }} slotProps={{ popper: { sx: { minWidth: 240 } } }}
      onChange={(_, value) => pick(value)} onInputChange={(_, value) => setDestination(value)}
      renderOption={({ key, ...props }, option) => { const known = destinations.find(item => item.name === option)?.km;
        return <li key={key} {...props}>{option}{known && !isCity(option) ? <small className="muted">&nbsp;· {fmt(known, 0)} km</small> : null}</li>; }}
      renderInput={params => <TextField {...params} size="small" placeholder="Cieľ" aria-label="Cieľ"
        onKeyDown={event => { if (event.key === 'Enter') setTimeout(() => kmInput.current?.select()); }} />} />
    <TextField size="small" type="number" value={km} placeholder={trip.destination === NO_DESTINATION ? '' : '≈ ' + fmt(trip.distance, 0)} inputRef={kmInput} sx={{ width: 96, flex: 'none' }}
      slotProps={{ htmlInput: { min: 1, step: 1, enterKeyHint: 'done', 'aria-label': 'Kilometre' }, input: { endAdornment: <small className="muted">km</small> } }}
      onChange={event => setKm(event.target.value)}
      onKeyDown={event => { if (event.key === 'Enter') { event.preventDefault(); finish(() => onSave(destination, km)); } }} />
    <Tooltip title="Dátum a spotreba"><IconButton size="small" aria-label="Ďalšie údaje jazdy" onClick={() => finish(() => onMore(destination, km))}>⋯</IconButton></Tooltip>
    <Tooltip title="Odstrániť jazdu"><IconButton size="small" aria-label="Odstrániť jazdu" onClick={() => finish(onDelete)}>🗑</IconButton></Tooltip>
  </div>;
}

const isCity = (name: string) => name.trim().toLowerCase() === 'mesto';
/** Náhodné km po meste: rovnomerne od 10 do limitu vozidla (pri limite pod 10 od 1). */
function cityKm(limit: number) {
  const low = limit >= 10 ? 10 : 1;
  return limit > 0 ? String(low + Math.floor(Math.random() * (limit - low + 1))) : '';
}

const WEEKDAYS =['Ne', 'Po', 'Ut', 'St', 'Št', 'Pi', 'So'];

export function MonthlyWizard({ vehicle, month, exportUrl, onSaved }:
  { vehicle:Row; month:string; onSaved:()=>void; exportUrl:(format:string)=>string }) {
  const [draft, setDraft] = useState<Draft>();
  const [problem, setProblem] = useState('');
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState('');
  const [text, setText] = useState('');
  const [tab, setTab] = useState<'chat'|'preview'>('preview');
  const [unseen, setUnseen] = useState(false);
  const [preview, setPreview] = useState<FileItem>();
  const [confirm, setConfirm] = useState<{ text:string; run:()=>Promise<void> }>();
  const [editing, setEditing] = useState<{ kind:'trip'|'receipt'|'book'; id:string }>();
  const [kmDraft, setKmDraft] = useState<string>();   // kilometre práve písané v okne jazdy (živý prepočet nádrže)
  useEffect(() => setKmDraft(undefined), [editing?.id]);
  const [hintOpen, setHintOpen] = useState<string>();   // tankovanie, pri ktorom je rozbalený tip k norme
  const [line, setLine] = useState<{ id:string; fresh:boolean }>();   // jazda upravovaná priamo v riadku (fresh = práve pridaná)
  const [checked, setChecked] = useState(false);
  const mobile = useMediaQuery('(max-width:900px)');
  const queue = useRef(Promise.resolve());
  const sensors = useSensors(useSensor(MouseSensor, { activationConstraint: { distance: 6 } }),
    useSensor(TouchSensor, { activationConstraint: { delay: 220, tolerance: 8 } }));
  const dragged = useRef(false);   // po potiahnutí myšou nasleduje klik – nesmie otvoriť úpravu riadku
  const chatEnd = useRef<HTMLDivElement>(null);
  const base = draft ? '/assistant/' + draft.id : '';
  const saved = draft?.status === 'saved';

  useEffect(() => {
    let active = true;
    setLoading(true);
    api.post('/vehicles/' + vehicle.id + '/assistant', { month: month + '-01' })
      .then(({ data }) => { if (active) setDraft(data); })
      .catch(error => { if (active) setProblem(errorText(error)); })
      .finally(() => { if (active) setLoading(false); });
    return () => { active = false; };
  }, [vehicle.id, month]);
  // posúva len okno chatu – scrollIntoView by pri každom uložení posunul aj celú stránku k chatu
  useEffect(() => { const log = chatEnd.current?.parentElement; if (log) log.scrollTop = log.scrollHeight; }, [draft?.messages.length, busy]);

  function accept(data: Draft) {
    setDraft(data);
    if (data.error) setProblem(data.error);  // Gemini problems stay visible; the draft is unchanged
    if (mobile && tab === 'chat' && data.highlight.length) setUnseen(true);
  }
  /** Draft changes run one after another so the server always sees them in the user's order. */
  function run(label: string, work: () => Promise<Draft | void>) {
    const next = queue.current.then(async () => {
      setBusy(label); setProblem('');
      try { const data = await work(); if (data) accept(data); }
      catch (error) {
        setProblem(errorText(error));
        if (draft) { try { accept((await api.get('/assistant/' + draft.id)).data); } catch { /* keep current view */ } }
      } finally { setBusy(''); }
    });
    queue.current = next;
    return next;
  }
  const operate = (operations: Operation[]) =>
    run('Ukladám zmenu…', async () => (await api.post(base + '/operations', { operations })).data);

  function send(event?: FormEvent) {
    event?.preventDefault();
    const message = text.trim();
    if (!draft || !message) return;
    setText('');
    void run('Asistent premýšľa…', async () => (await api.post(base + '/messages', { text: message })).data);
  }
  function receiptEdit(receipt: Receipt, field: string, value: string) {
    if (!value) return operate([{ action: 'update_receipt', row: receipt.id, clear: [field] }]);
    const numeric = ['liters', 'gross', 'vat'].includes(field) ? value.replace(',', '.') : field === 'odo' ? Number(value) : value;
    return operate([{ action: 'update_receipt', row: receipt.id, [field]: numeric }]);
  }
  /** Typ jazdy: v meste je cieľ vždy „Mesto“, pri prechode na mimo mesta treba cieľ vybrať. */
  function tripCategory(trip: Trip, value: string) {
    if (value === 'mesto') return operate([{ action: 'update_trip', row: trip.id, category: value, destination: 'Mesto' }]);
    return operate([{ action: 'update_trip', row: trip.id, category: value,
      ...(trip.category === 'mesto' ? { destination: 'Doplňte cieľ' } : {}) }]);
  }
  function tripEdit(trip: Trip, field: string, value: string) {
    if (field === 'km') return operate([value ? { action: 'update_trip', row: trip.id, km: Number(value) }
      : { action: 'update_trip', row: trip.id, clear: ['km'] }]);
    if (!value) return;
    return operate([{ action: 'update_trip', row: trip.id, [field]: value }]);
  }
  /** Tachometer tankovania, ktoré už je v knihe: uloží sa priamo do knihy jázd, koncept sa potom prepočíta. */
  const bookOdo = (fuel: SavedFuel, value: string) => run('Ukladám tankovanie…', async () => {
    await api.put('/vehicles/' + vehicle.id + '/fuel/' + fuel.id, { day: fuel.day.slice(0, 10), odo: value ? Number(value) : null,
      liters: fuel.liters, gross: fuel.gross, vat: fuel.vat, station: fuel.station, clock: fuel.clock || null, note: fuel.note,
      measured: fuel.measured });
    return (await api.post(base + '/operations', { operations: [{ action: 'refresh' }] })).data;
  });
  function odometer(field: 'start_odo'|'end_odo', value: string) {
    return operate([value ? { action: 'set_odometers', [field]: Number(value) } : { action: 'set_odometers', clear: [field] }]);
  }
  /** New row on a given day, then its editor opens. */
  const addRow = (action: 'add_trip'|'add_receipt', day: string) => run('Pridávam…', async () => {
    const before = new Set([...(draft?.trips ?? []).map(t => t.id), ...(draft?.receipts ?? []).map(r => r.id)]);
    const data = (await api.post(base + '/operations', { operations: [action === 'add_trip'
      ? { action, day, destination: 'Doplňte cieľ' } : { action, day }] })).data as Draft;
    const created = [...data.trips.map(t => t.id), ...data.receipts.map(r => r.id)].find(id => !before.has(id));
    if (created && action === 'add_trip') setLine({ id: created, fresh: true });
    else if (created) setEditing({ kind: 'receipt', id: created });
    return data;
  });
  /** Uloží cieľ a km z riadku jednou zmenou; prázdna nová jazda sa zahodí. */
  function saveLine(trip: Trip, destination: string, km: string) {
    setLine(undefined);
    const fresh = line?.fresh && line.id === trip.id;
    if (!destination && fresh) return operate([{ action: 'delete_trip', row: trip.id }]);
    const op: Operation = { action: 'update_trip', row: trip.id };
    if (destination && destination !== trip.destination) op.destination = destination;
    const typed = km.trim() ? Math.round(Number(km)) : null;
    if (typed != null && (typed !== trip.distance || !trip.km_confirmed)) op.km = typed;
    if (typed == null && trip.km_confirmed) op.clear = ['km'];
    return Object.keys(op).length > 2 ? operate([op]) : undefined;
  }
  const rank = (id: string) => { const order = draft?.tank?.order ?? []; const at = order.indexOf(id); return at < 0 ? order.length : at; };
  /** Je jazda a neskôr ako b (deň, v rámci dňa poradie riadkov)? */
  const later = (a: { id:string; day:string }, b: { id:string; day:string }) => a.day > b.day || (a.day === b.day && rank(a.id) > rank(b.id));
  function cancelLine(trip: Trip) {
    setLine(undefined);
    if (line?.fresh && line.id === trip.id) void operate([{ action: 'delete_trip', row: trip.id }]);
  }
  const approve = () => run('Ukladám výkaz…', async () => {
    const data = (await api.post(base + '/approve', { version: draft!.version, receipts_checked: checked })).data as Draft;
    if (data.status === 'saved') onSaved();
    return data;
  });
  const discard = () => run('Mažem koncept…', async () => {
    await api.delete(base);
    return (await api.post('/vehicles/' + vehicle.id + '/assistant', { month: month + '-01' })).data;
  });

  if (loading) return <div className="spinner"><CircularProgress size={30} /></div>;
  if (!draft) return <Alert severity="warning">{problem || 'Sprievodcu sa nepodarilo otvoriť.'}</Alert>;
  const lit = new Set(draft.highlight);
  const rowKey = (id: string) => id + (lit.has(id) ? '-' + draft.version : '');
  const locked = saved || Boolean(busy);
  const delta = draft.distance;
  const bookTrips = saved ? [] : draft.saved.trips;

  const [year, monthNumber] = draft.month.split('-').map(Number);
  const close = draft.closing;
  const bookFuel = saved ? [] : draft.saved.fuels;
  const blocking = [...draft.receipt_problems, ...draft.problems,
    ...(draft.distance != null && draft.trips.length && draft.distance !== draft.planned
      ? [`Súčet km jázd (${fmt(draft.planned, 0)} km) nesedí s tachometrom (${fmt(draft.distance, 0)} km).`] : [])];
  const warnings = draft.tank?.warnings ?? [];
  /** Spotreba jazdy a stav nádrže po nej a na konci dňa; počas písania kilometrov orientačný prepočet.
   *  Tankuje sa do plna, takže jazdy medzi tankovaniami spotrebujú, čo sa potom dotankovalo (burned pri tankovaní). */
  const fuelInfo = (item: Trip) => {
    const row = draft.tank?.rows[item.id], end = draft.tank?.days[item.day];
    if (!draft.tank?.planned || !row || row.used == null) return null;
    const typed = kmDraft != null && kmDraft.trim() !== '' && Number(kmDraft) >= 0 ? Number(kmDraft) : null;
    const window = row.window ? draft.tank.rows[row.window] : undefined;
    const windowKm = window?.km != null ? window.km + (typed == null ? 0 : typed - item.distance) : null;
    const average = window?.burned != null && windowKm ? Number(window.burned) * 100 / windowKm : null;
    const norm = Number(item.category === 'mesto' ? vehicle.city_rate : vehicle.outside_rate);
    // po poslednom tankovaní sa ráta podľa normy, inak sa mení len priemer okna (nádrž pri tankovaní je plná)
    const change = typed == null || window ? 0 : typed * norm / 100 - Number(row.used);
    const value = (base: string | number | undefined) => fmt(Number(base ?? 0) - change, 1) + ' l';
    return <div className={'trip-fuel' + (typed != null && typed !== item.distance ? ' typed' : '')}>
      {average != null
        ? <div><span>Priemer medzi tankovaniami</span><b>{fmt(average, 1)} l/100 km</b><small>{fmt(windowKm, 0)} km, {fmt(window?.burned, 1)} l · norma {fmt(norm, 1)}</small></div>
        : <div><span>Priemer medzi tankovaniami</span><small>po tejto jazde už v mesiaci nie je tankovanie – spotreba podľa normy {fmt(norm, 1)} l/100 km</small></div>}
      <div><span>Spotreba jazdy</span><b>{fmt(typed != null && average != null ? typed * average / 100 : Number(row.used) + change, 1)} l</b></div>
      <div><span>V nádrži po jazde</span><b>{value(row.after)}</b></div>
      <div><span>Na konci dňa</span><b>{value(end)}</b></div>
      {/* miesto ostáva aj po uložení, inak by sa okno pri kliknutí na Hotovo zmenšilo a klik by minul tlačidlo */}
      <small className="muted" style={{ visibility: typed != null && typed !== item.distance ? 'visible' : 'hidden' }}>Orientačne pri {fmt(typed ?? 0, 0)} km.
        Po uložení sa prepočítajú aj ďalšie dni; kilometre ostatných jázd sa upravia tak, aby súčet sedel s tachometrom.</small>
    </div>;
  };
  const used = (id: string) => { const row = draft.tank?.rows[id];
    return row?.per100 != null ? <span className="md-fuel" title={row.estimate ? 'Predbežne podľa normy vozidla, spresní sa po ďalšom tankovaní'
      : 'Spotreba od tankovania po tankovanie (nádrž sa tankuje do plna)'}> · {row.estimate ? '≈ ' : ''}{fmt(row.per100, 1)} l/100 km</span> : null; };
  /** Pri tankovaní: km od predošlého tankovania, priemer na 100 km a koľko km by sedelo s normou (natankované l × 100 / norma). */
  const sinceRefuel = (id: string) => { const row = draft.tank?.rows[id];
    return row?.per100 != null ? <small className="md-per100"> · {fmt(row.km, 0)} km od predošlého · <b>{fmt(row.per100, 1)} l/100 km</b>
      {row.norm_km != null && <> · pre normu ≈ <b>{fmt(row.norm_km, 0)} km</b></>}</small> : null; };
  const undated = draft.receipts.filter(receipt => !receipt.day);
  const trip = editing?.kind === 'trip' ? draft.trips.find(item => item.id === editing.id) : undefined;
  const receipt = editing?.kind === 'receipt' ? draft.receipts.find(item => item.id === editing.id) : undefined;
  const bookEdit = editing?.kind === 'book' ? draft.saved.fuels.find(item => item.key === editing.id) : undefined;
  const receiptFile = receipt && draft.files.find(item => item.id === receipt.file_id);
  const flagged = (item: Receipt, field: string) => item.missing.includes(field) || item.unreadable.includes(field);
  const needsReview = draft.receipts.length > 0;
  const approveText = [
    `Uložiť ${draft.trips.length} ${plural(draft.trips.length, 'jazdu', 'jazdy', 'jázd')} (${fmt(draft.planned - draft.saved.km, 0)} km) a ${draft.receipts.length} ${refuels(draft.receipts.length)} do knihy jázd?`,
    draft.saved.km || draft.saved.fuels.length ? 'Jazdy a tankovania, ktoré už sú v knihe, zostanú bez zmeny.' : '',
    draft.replace_existing ? `Nahradia sa skôr uložené odhadované jazdy (${draft.existing.replaceable}).` : '',
    'Odhadované jazdy zostanú vo výkaze označené.'].filter(Boolean).join(' ');
  const readDay = draft.end_day ?? draft.days[draft.days.length - 1].day;
  let level = draft.tank ? Number(draft.tank.opening) : 0;

  /** Štítok pri tankovaní: koľko km chýba alebo prebýva v jazdách od predošlého tankovania, aby priemer sedel s normou. */
  const normChip = (id: string) => { const row = draft.tank?.rows[id];
    if (!draft.tank?.planned || !row?.status) return null;
    const label = row.status === 'ok' ? (mobile ? '✓' : '✓ v norme')
      : (row.status === 'low' ? '▲ +' : '▼ −') + fmt(Math.abs(row.gap ?? 0), 0) + (mobile ? '' : ' km');
    const toggle = (event: { stopPropagation: () => void }) => { event.stopPropagation(); if (row.hint) setHintOpen(hintOpen === id ? undefined : id); };
    return <span className={'md-tag norm ' + row.status} role={row.hint ? 'button' : undefined} tabIndex={row.hint ? 0 : undefined}
      aria-expanded={row.hint ? hintOpen === id : undefined}
      title={row.status === 'ok' ? 'Priemer od predošlého tankovania je blízko normy' : 'Koľko km chýba / prebýva do normy – ťuknite pre tip'}
      onClick={toggle} onKeyDown={event => { if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); toggle(event); } }}>{label}</span>;
  };
  const normHint = (id: string) => { const text = draft.tank?.rows[id]?.hint;
    return hintOpen === id && text ? <div className="md-hint">{text}</div> : null; };
  const offNorm = draft.tank?.planned ? draft.tank.order.filter(id => draft.tank!.rows[id]?.hint) : [];

  const receiptButton = (item: Receipt) => <button key={rowKey(item.id)} type="button" disabled={locked}
    className={'md-item fuel' + (lit.has(item.id) ? ' changed' : '') + (item.missing.length || (item.duplicate && !item.duplicate_ok) ? ' bad' : '')}
    onClick={() => setEditing({ kind: 'receipt', id: item.id })}>
    <span className="md-icon" aria-hidden>⛽</span>
    <span className="md-main">{item.liters ? fmt(item.liters, 2) + ' l' : 'litre ?'} · {item.gross ? fmt(item.gross, 2) + ' €' : 'suma ?'}
      {item.station && <small> · {item.station}</small>}{item.odo != null && <small> · tach. {fmt(item.odo, 0)} km</small>}{sinceRefuel(item.id)}</span>
    <span className="md-tags">{normChip(item.id)}<span className="md-tag">bloček {item.id}</span>
      {item.missing.length > 0 && <span className="md-tag bad">doplniť</span>}
      {item.duplicate && !item.duplicate_ok && <span className="md-tag bad">možná duplicita</span>}</span>
  </button>;

  const tripButton = (item: Trip) => <button type="button" disabled={locked}
    className={'md-item trip' + (lit.has(item.id) ? ' changed' : '') + (item.warning ? ' warn' : '')}
    onClick={() => setLine({ id: item.id, fresh: false })}>
    <span className="md-main"><b>{item.destination}</b> · {fmt(item.distance, 0)} km{used(item.id)}
      <small className="wide-only"> · {fmt(item.start_odo, 0)} → {fmt(item.end_odo, 0)}</small></span>
    <span className="md-tags">
      <span className={'md-tag' + (item.day_confirmed && item.km_confirmed ? ' sure' : '')}>
        {item.day_confirmed && item.km_confirmed ? (mobile ? '✓' : 'potvrdené') : item.day_confirmed ? 'deň potvrdený' : item.km_confirmed ? 'km potvrdené' : 'odhad'}</span>
      {item.warning && <Tooltip title={item.warning}><span className="md-tag bad">⚠</span></Tooltip>}</span>
  </button>;
  const bookTripRow = (book: SavedTrip) => <div className="md-item trip book">
    <span className="md-main"><b>{book.destination || 'jazda'}</b> · {fmt(book.distance, 0)} km{used(book.key)}
      <small className="wide-only"> · {fmt(book.start_odo, 0)} → {fmt(book.end_odo, 0)}</small></span>
    <span className="md-tags"><span className="md-tag book">v knihe</span></span></div>;
  const bookFuelRow = (item: SavedFuel) => <button type="button" disabled={locked} className="md-item fuel book"
    onClick={() => setEditing({ kind: 'book', id: item.key })}>
    <span className="md-icon" aria-hidden>⛽</span>
    <span className="md-main">{fmt(item.liters, 2)} l · {fmt(item.gross, 2)} €<small> · {item.station}</small>
      {item.odo != null && <small> · tach. {fmt(item.odo, 0)} km</small>}{sinceRefuel(item.key)}</span>
    <span className="md-tags">{normChip(item.key)}<Tooltip title={item.note || 'kniha jázd'}><span className="md-tag book">v knihe</span></Tooltip></span></button>;

  const dayIds: Record<string, string[]> = {};   // poradie riadkov každého dňa, ako sú zobrazené (pre presúvanie)
  /** Pustenie riadku: nové poradie dňa ide na server; riadok pustený na iný deň sa ignoruje. */
  const dropRow = ({ active, over }: DragEndEvent) => {
    setTimeout(() => { dragged.current = false; });
    const from = String(active.id), to = over ? String(over.id) : '';
    const day = Object.keys(dayIds).find(key => dayIds[key].includes(from));
    if (!day || from === to || !dayIds[day].includes(to)) return;
    const ids = dayIds[day];
    void operate([{ action: 'reorder', day, rows: arrayMove(ids, ids.indexOf(from), ids.indexOf(to)) }]);
  };

  const previewPanel = <section className="wizard-preview" aria-label="Náhľad mesiaca">
    <Paper variant="outlined" className="panel">
      <div className="summary-strip"><h2>{String(vehicle.registration)} · {monthName(monthNumber)} {year}</h2>
        {saved ? <Chip color="success" label="Výkaz uložený" /> : <Chip variant="outlined" label="Koncept – ukladá sa priebežne" />}</div>
      <div className="odo-grid">
        <TextField size="small" type="number" label="Tachometer na začiatku (km)" disabled={locked}
          key={'s' + draft.start_odo} defaultValue={draft.start_odo ?? ''} className={lit.has('odo') ? 'changed-field' : ''}
          helperText={'Podľa knihy jázd ' + fmt(draft.expected_start, 0) + ' km'}
          onBlur={event => { if (event.target.value !== String(draft.start_odo ?? '')) void odometer('start_odo', event.target.value); }} />
        <TextField size="small" type="number" label="Tachometer na konci (km)" disabled={locked}
          key={'e' + draft.end_odo} defaultValue={draft.end_odo ?? ''} className={lit.has('odo') ? 'changed-field' : ''}
          helperText={draft.end_odo == null ? 'Doplňte alebo napíšte asistentovi' : close.estimated
            ? `Stav k ${dateLabel(close.day)} odhadnutý na ${fmt(close.odo, 0)} km` : ' '}
          onBlur={event => { if (event.target.value !== String(draft.end_odo ?? '')) void odometer('end_odo', event.target.value); }} />
        <TextField size="small" type="date" label="Odčítané dňa" disabled={locked}
          key={'d' + (draft.end_day ?? '')} defaultValue={readDay}
          className={lit.has('odo') ? 'changed-field' : ''} slotProps={{ inputLabel: { shrink: true } }}
          helperText={draft.end_day ? 'jazdy zadávajte do tohto dňa' : 'posledný deň mesiaca'}
          onBlur={event => { const value = event.target.value; if (value && value !== readDay)
            void operate([{ action: 'set_odometers', end_day: value }]); }} />
      </div>
      <div className="month-sum">
        <span>Najazdené za mesiac <b>{delta != null ? fmt(delta, 0) + ' km' : '–'}</b></span>
        {(draft.trips.length > 0 || bookTrips.length > 0) && <Chip size="small" variant="outlined" color={delta === draft.planned ? 'success' : 'error'}
          label={'v jazdách ' + fmt(draft.planned, 0) + ' km'} />}
        {draft.tank && <span className="muted">Nádrž {fmt(draft.tank.opening, 1)} l
          {draft.tank.planned ? ` → ${fmt(draft.tank.closing, 1)} l` : ''} · natankované {fmt(draft.tank.purchased, 1)} l</span>}
      </div>
      {!saved && (draft.saved.fuels.length > 0 || draft.existing.manual > 0) && <Alert severity="info" sx={{ mt: 1.5 }}>
        Načítané z knihy jázd:
        {draft.saved.fuels.length > 0 && <> {draft.saved.fuels.length} {refuels(draft.saved.fuels.length)} ({fmt(draft.saved.fuels.reduce((sum, f) => sum + Number(f.liters), 0), 1)} l)</>}
        {draft.saved.fuels.length > 0 && draft.existing.manual > 0 && ' a'}
        {draft.existing.manual > 0 && <> {draft.existing.manual} {plural(draft.existing.manual, 'ručne zapísaná jazda', 'ručne zapísané jazdy', 'ručne zapísaných jázd')} ({fmt(draft.existing.manual_km, 0)} km)</>}.
        Sú označené „v knihe“ a nemenia sa; návrh dopočíta iba zvyšné kilometre.</Alert>}
      {draft.existing.replaceable > 0 && !saved && <Alert severity="warning" sx={{ mt: 1.5 }} className={lit.has('existing') ? 'changed-field' : ''}>
        Mesiac už obsahuje jazdy uložené skôr ako mesačný odhad: {draft.existing.replaceable} ({fmt(draft.existing.km, 0)} km).
        <div><FormControlLabel control={<Switch checked={draft.replace_existing} disabled={locked}
          onChange={event => void operate([{ action: 'set_replace', replace: event.target.checked }])} />}
          label="Nahradiť uložený odhad týmto návrhom (staré jazdy sa odstránia až pri schválení)" /></div></Alert>}
      {!saved && draft.next_trip?.can_shorten && <Alert severity={draft.next_trip.on ? 'info' : 'warning'} sx={{ mt: 1.5 }}
        className={lit.has('odo') ? 'changed-field' : ''}>
        V knihe je jazda {dateLabel(draft.next_trip.day)} ({draft.next_trip.destination || 'bez cieľa'}) od {fmt(draft.next_trip.start_odo, 0)} km,
        ale tento mesiac končí na {fmt(draft.end_odo, 0)} km.
        <div><FormControlLabel control={<Switch checked={draft.next_trip.on} disabled={locked}
          onChange={event => void operate([{ action: 'set_shorten_next', replace: event.target.checked }])} />}
          label={`Skrátiť jazdu ${dateLabel(draft.next_trip.day)}: pri uložení bude ${fmt(draft.end_odo, 0)} → ${fmt(draft.next_trip.end_odo, 0)} km`} /></div></Alert>}
    </Paper>

    <Paper variant="outlined" className="panel">
      <div className="summary-strip"><h2>Mesiac po dňoch</h2>
        {!saved && offNorm.length > 0 && <Chip size="small" color="warning" variant="outlined"
          label={`${offNorm.length} ${plural(offNorm.length, 'úsek', 'úseky', 'úsekov')} mimo normy`}
          onClick={() => { setHintOpen(offNorm[0]); document.getElementById('md-' + offNorm[0])?.scrollIntoView({ block: 'center', behavior: 'smooth' }); }} />}
        {!saved && draft.assistant.configured && <Button size="small" disabled={locked} onClick={() => { if (mobile) setTab('chat');
          void run('Asistent kontroluje mesiac…', async () => (await api.post(base + '/messages', { text: 'Skontroluj mesiac.' })).data); }}>Poradiť s normou</Button>}</div>
      {!draft.trips.length && !saved && <p className="muted">Kliknutím na „+“ pri dni pridáte jazdu alebo tankovanie. Asistent v chate
        poradí, čo upraviť, aby spotreba medzi tankovaniami sedela s normou.</p>}
      {draft.trips.length > 0 && <p className="muted md-legend"><span className="md-tag">odhad</span> km dopočítal systém ·
        <span className="md-tag sure">potvrdené</span> uviedli ste vy · <span className="md-tag book">v knihe</span> už uložené, nemení sa ·
        kliknutím na jazdu alebo bloček ho upravíte</p>}
      {draft.files.filter(file => file.status !== 'done').map(file => <Alert key={file.id} sx={{ mt: 1 }}
        severity={file.status === 'error' ? 'error' : 'info'} action={!saved && <>
          <Button size="small" disabled={locked} onClick={() => void run('Čítam bločky…', async () => (await api.post(base + '/extract')).data)}>
            {file.status === 'error' ? 'Skúsiť znova' : 'Spracovať'}</Button>
          <Button size="small" color="inherit" disabled={locked} onClick={() => void operate([{ action: 'delete_file', row: file.id }])}>Odstrániť</Button></>}>
        <Button size="small" onClick={() => setPreview(file)}>{file.name}</Button> {file.status === 'error' ? file.error : 'čaká na spracovanie'}
      </Alert>)}
      {!saved && blocking.length > 0 && <Alert severity="error" sx={{ mt: 1 }}><b>Bráni uzavretiu mesiaca</b>
        <ul className="tight">{blocking.map(item => <li key={item}>{item}</li>)}</ul></Alert>}
      {!saved && warnings.length > 0 && <Alert severity="info" sx={{ mt: 1 }}><b>Upozornenia</b> (uzavretiu nebránia)
        <ul className="tight">{warnings.map(item => <li key={item}>{item}</li>)}</ul></Alert>}
      {undated.length > 0 && <div className="md-undated"><b>Bločky bez dátumu:</b> {undated.map(receiptButton)}</div>}
      {draft.tank?.planned && <div className="md-head" aria-hidden><span>Deň</span><span>Jazdy a tankovania</span><span>Nádrž večer</span><span/></div>}
      <DndContext sensors={sensors} collisionDetection={closestCenter} onDragStart={() => { dragged.current = true; }}
        onDragEnd={dropRow} onDragCancel={() => setTimeout(() => { dragged.current = false; })}>
      <ol className="month-days">{draft.days.map(info => {
        const date = new Date(info.day + 'T12:00:00');
        const entries = [
          ...draft.trips.filter(item => item.day === info.day).map(item => line?.id === item.id
            ? { id: item.id, movable: false, node: <TripLine trip={item} destinations={draft.destinations} cityLimit={Number(vehicle.city_limit ?? 0)}
                rest={draft.end_odo == null || [...draft.trips.map(t => ({ id: t.id, day: t.day })), ...bookTrips.map(t => ({ id: t.key, day: t.day.slice(0, 10) }))]
                  .some(t => t.id !== item.id && later(t, item)) ? null : draft.end_odo - item.start_odo}
                onSave={(destination, km) => void saveLine(item, destination, km)} onCancel={() => cancelLine(item)}
                onDelete={() => { setLine(undefined); void operate([{ action: 'delete_trip', row: item.id }]); }}
                onMore={(destination, km) => { void saveLine(item, destination, km); setEditing({ kind: 'trip', id: item.id }); }} /> }
            : { id: item.id, movable: true, node: tripButton(item) }),
          ...bookTrips.filter(item => item.day.slice(0, 10) === info.day).map(item => ({ id: item.key, movable: false, node: bookTripRow(item) })),
          ...bookFuel.filter(item => item.day.slice(0, 10) === info.day).map(item => ({ id: item.key, movable: item.odo == null, node: <>{bookFuelRow(item)}{normHint(item.key)}</> })),
          ...draft.receipts.filter(item => item.day === info.day).map(item => ({ id: item.id, movable: item.odo == null, node: <>{receiptButton(item)}{normHint(item.id)}</> })),
        ].sort((a, b) => rank(a.id) - rank(b.id));
        dayIds[info.day] = entries.map(entry => entry.id);
        if (draft.tank?.days[info.day] != null) level = Number(draft.tank.days[info.day]);
        const empty = !entries.length;
        if (info.after_reading && empty) return null;  // za dátumom odčítania tachometra sa nič neplánuje; deň s tankovaním ostane viditeľný
        const off = info.weekend || info.holiday;
        const note = info.before_start ? 'pred začiatkom evidencie' : info.after_reading ? 'po odčítaní tachometra'
          : info.holiday ? 'sviatok' : info.weekend ? 'víkend' : '';
        return <li key={info.day} className={'md-day' + (off ? ' off' : '') + (info.after_reading || info.before_start ? ' out' : '') + (empty ? ' empty' : '')}>
          <div className="md-date"><b>{WEEKDAYS[date.getDay()]}</b> {date.getDate()}. {date.getMonth() + 1}.</div>
          <div className="md-items" onClickCapture={event => { if (dragged.current) { event.stopPropagation(); event.preventDefault(); } }}>
            <SortableContext items={dayIds[info.day]} strategy={verticalListSortingStrategy}>
              {entries.map(entry => <SortRow key={rowKey(entry.id)} id={entry.id} disabled={locked || !entry.movable || entries.length < 2}>{entry.node}</SortRow>)}
            </SortableContext>
            {empty && <span className="md-none">{note || '–'}</span>}
          </div>
          <div className="md-tank" title="V nádrži na konci dňa (po tankovaní plná)">{draft.tank?.planned && !info.before_start && !info.after_reading ? fmt(level, 1) + ' l' : ''}</div>
          <div className="md-add">{!saved && !info.before_start && !info.after_reading && <>
            <Tooltip title="Pridať jazdu"><IconButton size="small" disabled={locked} aria-label={'Pridať jazdu ' + date.getDate() + '. ' + (date.getMonth() + 1) + '.'}
              onClick={() => void addRow('add_trip', info.day)}>+</IconButton></Tooltip>
            <Tooltip title="Pridať tankovanie (bloček)"><IconButton size="small" disabled={locked} aria-label={'Pridať tankovanie ' + date.getDate() + '. ' + (date.getMonth() + 1) + '.'}
              onClick={() => void addRow('add_receipt', info.day)}>⛽</IconButton></Tooltip></>}</div>
        </li>;
      })}</ol>
      </DndContext>
      {!saved && draft.trips.length > 0 && <p className="muted">Jazdy a tankovania v rámci dňa môžete potiahnuť do poradia, v akom sa stali
        (na mobile riadok podržte a potom ťahajte). Tankovanie s tachometrom sa radí podľa neho.</p>}
      {draft.days.some(info => info.after_reading) && <p className="muted">Dni po {shortDate(readDay)} ako dátum odčítania tachometra sa nezobrazujú (okrem dní s jazdou alebo tankovaním).</p>}
    </Paper>

    <Paper variant="outlined" className="panel approve-panel">
      {saved ? <>
        <Alert severity="success">Výkaz je uložený v knihe jázd: {draft.trips.length} {plural(draft.trips.length, 'jazda', 'jazdy', 'jázd')} a {draft.receipts.length} {refuels(draft.receipts.length)}.
          Odhadované jazdy sú vo výkaze označené ako mesačný odhad.</Alert>
        <div className="actions" style={{ marginTop: 14 }}>
          <Button variant="contained" href={exportUrl('pdf')}>Stiahnuť PDF výkaz</Button>
          <Button variant="outlined" href={exportUrl('xlsx')}>Stiahnuť XLSX</Button>
          <Button color="inherit" onClick={() => setConfirm({ text: 'Zavrieť uložený koncept a začať nový? Uložené jazdy a tankovania zostanú v evidencii.', run: discard })}>Nový koncept</Button>
        </div></> : <>
        <h2>Schválenie</h2>
        <p>Do knihy jázd sa nič nezapíše, kým výkaz neschválite. Jazdy a tankovania sa uložia naraz.</p>
        {needsReview && <FormControlLabel control={<Checkbox checked={checked} disabled={locked} onChange={event => setChecked(event.target.checked)} />}
          label={`Údaje z ${draft.receipts.length === 1 ? 'bločku' : 'bločkov'} (${draft.receipts.length}) som skontroloval/a podľa originálov`} />}
        <div className="actions" style={{ marginTop: 12 }}>
          <Button size="large" variant="contained" color="success" disabled={!draft.can_approve || locked || (needsReview && !checked)}
            onClick={() => setConfirm({ text: approveText, run: approve })}>
            Schváliť a uložiť výkaz</Button>
          <Button color="error" disabled={locked} onClick={() => setConfirm({ text: 'Zahodiť celý koncept vrátane chatu a nahraných bločkov?', run: discard })}>Zahodiť koncept</Button>
        </div>
        {!draft.can_approve && <small className="muted">Schváliť sa dá, keď sú jazdy zadané, súčet km sedí s tachometrom a nič nie je na kontrolu.</small>}</>}
    </Paper>

    <Dialog open={Boolean(trip || receipt || bookEdit)} onClose={() => setEditing(undefined)} fullWidth maxWidth="xs"
      sx={{ '& .MuiDialog-container': { alignItems: 'flex-start' } }}>
      {bookEdit && <>
        <DialogTitle>Tankovanie {dateLabel(bookEdit.day)} (v knihe)</DialogTitle>
        <DialogContent className="edit-dialog">
          <p className="muted">{fmt(bookEdit.liters, 2)} l · {fmt(bookEdit.gross, 2)} € · {bookEdit.station}{bookEdit.note ? ' · ' + bookEdit.note : ''}</p>
          <Cell label="Tachometer (km)" type="number" value={bookEdit.odo} disabled={locked} onSave={value => void bookOdo(bookEdit, value)}
            helper="Uloží sa hneď do knihy jázd. Bez tachometra sa tankovanie radí podľa poradia v dni." />
        </DialogContent>
        <DialogActions><Button variant="contained" onClick={() => setEditing(undefined)}>Hotovo</Button></DialogActions>
      </>}
      {trip && <>
        <DialogTitle>Jazda {trip.id}</DialogTitle>
        <DialogContent className="edit-dialog">
          <Cell label="Dátum" type="date" value={trip.day} disabled={locked} onSave={value => void tripEdit(trip, 'day', value)} />
          <Cell label="Typ" select value={trip.category} disabled={locked} onSave={value => void tripCategory(trip, value)}>
            <MenuItem value="mesto">mesto</MenuItem><MenuItem value="mimo mesto">mimo mesta</MenuItem></Cell>
          <Autocomplete key={trip.id + trip.destination} freeSolo autoSelect disabled={locked || trip.category === 'mesto'}
            options={draft.destinations.map(item => item.name)}
            defaultValue={trip.destination === 'Doplňte cieľ' ? '' : trip.destination}
            onChange={(_, value) => { if (value && value.trim() && value !== trip.destination) void tripEdit(trip, 'destination', value.trim()); }}
            renderOption={({ key, ...props }, option) => { const known = draft.destinations.find(item => item.name === option)?.km;
              return <li key={key} {...props}>{option}{known ? <small className="muted">&nbsp;· {fmt(known, 0)} km</small> : null}</li>; }}
            renderInput={params => <TextField {...params} size="small" label="Cieľ" error={trip.destination === 'Doplňte cieľ'}
              helperText={trip.category === 'mesto' ? 'jazda po meste' : 'Cieľ, kam ste už išli, doplní rovnaké km ako naposledy.'} />} />
          <Cell label="Kilometre" type="number" value={trip.distance} disabled={locked} onSave={value => { setKmDraft(undefined); void tripEdit(trip, 'km', value); }}
            onType={setKmDraft}
            helper={trip.km_confirmed ? 'potvrdené vami – vymažte, ak ich má dopočítať systém' : 'dopočítané z tachometra; zadajte, ak ich poznáte'} />
          {fuelInfo(trip)}
          <p className="muted">Tachometer {fmt(trip.start_odo, 0)} → {fmt(trip.end_odo, 0)} km · {trip.day_confirmed ? 'dátum potvrdený' : 'dátum odhadnutý'}</p>
          {trip.warning && <Alert severity="warning">{trip.warning}</Alert>}
        </DialogContent>
        <DialogActions><Button color="error" disabled={locked} onClick={() => { setEditing(undefined); void operate([{ action: 'delete_trip', row: trip.id }]); }}>Odstrániť jazdu</Button>
          <Button variant="contained" onClick={() => setEditing(undefined)}>Hotovo</Button></DialogActions>
      </>}
      {receipt && <>
        <DialogTitle>Bloček {receipt.id}</DialogTitle>
        <DialogContent className="edit-dialog">
          {receiptFile && <Button size="small" onClick={() => setPreview(receiptFile)}>Zobraziť originál ({receiptFile.name})</Button>}
          <Cell label="Dátum" type="date" value={receipt.day} error={flagged(receipt, 'day')} disabled={locked} onSave={value => void receiptEdit(receipt, 'day', value)} />
          <Cell label="Stanica" value={receipt.station} error={flagged(receipt, 'station')} disabled={locked} onSave={value => void receiptEdit(receipt, 'station', value)} />
          <Cell label="Litre" value={receipt.liters && Number(receipt.liters)} error={flagged(receipt, 'liters')} disabled={locked} onSave={value => void receiptEdit(receipt, 'liters', value)} />
          <Cell label="Suma s DPH (€)" value={receipt.gross && Number(receipt.gross)} error={flagged(receipt, 'gross')} disabled={locked} onSave={value => void receiptEdit(receipt, 'gross', value)} />
          <Cell label="Tachometer (km)" type="number" value={receipt.odo} error={receipt.unreadable.includes('odo')} disabled={locked}
            helper="iba ak je na bločku" onSave={value => void receiptEdit(receipt, 'odo', value)} />
          {receipt.currency && receipt.currency !== 'EUR' && <Cell label="Mena" value={receipt.currency} error disabled={locked} onSave={value => void receiptEdit(receipt, 'currency', value)} />}
          {receipt.missing.length > 0 && <Alert severity="error">Doplňte: {receipt.missing.map(field => receiptLabels[field]).join(', ')}</Alert>}
          {receipt.duplicate && !receipt.duplicate_ok && <Alert severity="warning" action={!receipt.duplicate.includes('mesačného sprievodcu') &&
            <Button size="small" disabled={locked} onClick={() => void operate([{ action: 'dismiss_duplicate', row: receipt.id }])}>Nie je duplicita</Button>}>
            Možná duplicita: {receipt.duplicate}</Alert>}
        </DialogContent>
        <DialogActions><Button color="error" disabled={locked} onClick={() => { setEditing(undefined); void operate([{ action: 'delete_receipt', row: receipt.id }]); }}>Odstrániť bloček</Button>
          <Button variant="contained" onClick={() => setEditing(undefined)}>Hotovo</Button></DialogActions>
      </>}
    </Dialog>
  </section>;

  const chatPanel = <section className="wizard-chat" aria-label="Chat s asistentom">
    <div className="chat-head"><b>Asistent</b><small className="muted">{draft.assistant.model}</small></div>
    {!draft.assistant.configured && <Alert severity="warning" className="chat-alert">Asistent nie je na serveri nastavený
      (chýba OPENROUTER_API_KEY). Koncept funguje ďalej – bločky, tachometre a jazdy zadajte ručne v náhľade.</Alert>}
    <div className="chat-log" aria-live="polite">
      {draft.messages.map((item, index) => {
        const rows = item.changed.filter(id => /^[BJ]\d+$/.test(id)).slice(0, 12);
        return <div key={index} className={'bubble ' + item.role}>
          {item.role === 'error' && <b>Asistent je nedostupný. </b>}{item.text}
          {rows.length > 0 && <div className="bubble-tags">{rows.map(id => <span key={id}>{id}</span>)}</div>}
        </div>;
      })}
      {busy && <div className="bubble assistant pending"><CircularProgress size={14} /> {busy}</div>}
      <div ref={chatEnd} />
    </div>
    {!saved && <form className="chat-form" onSubmit={send}>
      <TextField multiline minRows={2} maxRows={6} fullWidth size="small" value={text} disabled={Boolean(busy)}
        placeholder="Napr. Skontroluj mesiac. / Čo mám spraviť s tankovaním 10. 12.?"
        slotProps={{ htmlInput: { maxLength: draft.limits.message, 'aria-label': 'Správa pre asistenta' } }}
        onChange={event => setText(event.target.value)}
        onKeyDown={event => { if (event.key === 'Enter' && !event.shiftKey) { event.preventDefault(); send(); } }} />
      <div className="actions">
        <Button type="submit" variant="contained" disabled={Boolean(busy) || !text.trim()}>Odoslať</Button>
      </div>
      <small className="muted">Text správ a údaje konceptu dostane na analýzu AI cez službu OpenRouter. Asistent iba radí – jazdy meníte vy.</small>
    </form>}
  </section>;

  return <div className="wizard">
    {problem && <Alert severity="error" onClose={() => setProblem('')}>{problem}</Alert>}
    {mobile ? <>
      <Tabs value={tab} onChange={(_, value) => { setTab(value); if (value === 'preview') setUnseen(false); }} variant="fullWidth">
        <Tab value="preview" label={unseen ? 'Náhľad mesiaca •' : 'Náhľad mesiaca'} /><Tab value="chat" label="Chat" />
      </Tabs>
      {tab === 'chat' ? chatPanel : previewPanel}
    </> : <div className="wizard-split">{previewPanel}{chatPanel}</div>}
    <Dialog open={Boolean(preview)} onClose={() => setPreview(undefined)} maxWidth="md" fullWidth>
      <DialogTitle>{preview?.name}</DialogTitle>
      <DialogContent>{preview && (preview.mime === 'application/pdf'
        ? <iframe className="receipt-frame" src={preview.url} title={preview.name} />
        : preview.mime.includes('hei') ? <Alert severity="info">Formát HEIC prehliadač nezobrazí. <a href={preview.url}>Stiahnuť originál</a></Alert>
        : <img className="receipt-image" src={preview.url} alt={preview.name} />)}</DialogContent>
      <DialogActions>{preview && <Button href={preview.url} target="_blank">Otvoriť originál</Button>}<Button onClick={() => setPreview(undefined)}>Zavrieť</Button></DialogActions>
    </Dialog>
    <Dialog open={Boolean(confirm)} onClose={() => setConfirm(undefined)}>
      <DialogTitle>Potvrdenie</DialogTitle><DialogContent>{confirm?.text}</DialogContent>
      <DialogActions><Button onClick={() => setConfirm(undefined)}>Zrušiť</Button>
        <Button variant="contained" onClick={() => { const action = confirm; setConfirm(undefined); void action?.run(); }}>Potvrdiť</Button></DialogActions>
    </Dialog>
  </div>;
}
