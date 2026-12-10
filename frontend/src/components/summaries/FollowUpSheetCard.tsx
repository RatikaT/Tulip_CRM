import { useEffect, useState } from 'react';
import {
  Box, Button, CircularProgress, FormControlLabel, IconButton, Switch, Table, TableBody, TableCell, TableHead,
  TableRow, Typography,
} from '@mui/material';
import KeyboardArrowRightIcon from '@mui/icons-material/KeyboardArrowRight';
import KeyboardArrowDownIcon from '@mui/icons-material/KeyboardArrowDown';
import DownloadIcon from '@mui/icons-material/Download';
import { toast } from 'react-toastify';
import api from '../../services/api';
import type { SpocItem, SpocReportParams } from '../../types/summary.types';
import type { DrawerContent } from './RecordDrawer';
import { C, SectionCard, errorDetail, monoSx } from './shared';

type Bucket = 'overdue' | 'due' | 'future' | 'new' | 'other';
interface SheetItem {
  type: 'lead' | 'enrollment';
  id: string;
  name: string;
  bucket: Bucket;
  date_label: string;
  actioned: boolean;
  actions: { at: string; what: string; by: string }[];
  status_start?: string;
  status_now?: string;
  service?: string;
  service_group?: string;
  why?: string;
}
type Counts = Record<Bucket, [number, number]>;
interface SheetRow { name: string; counts: Counts; by_service?: Record<string, Counts>; items: SheetItem[] }
interface SheetPart { rows: SheetRow[]; totals: Counts; totals_by_service?: Record<string, Counts> }
interface FollowUpSheet {
  start: string; end: string; future_from: string; future_to: string;
  services?: string[];
  leads: SheetPart; enrollments: SheetPart;
}
const NO_SERVICE = 'Service not defined';

const BUCKET_LABEL: Record<Bucket, string> = { overdue: 'Overdue', due: 'Due', future: 'Future (1 week)', new: 'New leads assigned', other: 'Worked on, not due' };
const d = (iso: string) => new Date(`${iso}T00:00:00`).toLocaleDateString('en-GB', { day: '2-digit', month: 'short' });

/** Sheet rows -> the drawer's item list (same look as the Daily SPOC Report). */
function toSpocItems(items: SheetItem[]): SpocItem[] {
  return items.map((i) => ({
    type: i.type,
    id: i.id,
    name: i.name,
    bucket: i.bucket === 'new' ? 'newL'
      : i.type === 'lead'
        ? (i.bucket === 'overdue' ? 'over' : i.bucket === 'due' ? 'due' : '')
        : (i.bucket === 'overdue' ? 'enrOver' : i.bucket === 'due' ? 'enrDue' : ''),
    why: i.type === 'lead'
      ? `${i.why ? `${i.why} · ` : `Follow-up ${i.date_label} · `}status then: ${i.status_start} · now: ${i.status_now}`
      : i.why || '',
    acted: i.actioned,
    actions: i.actions,
    service: i.service || NO_SERVICE,
  })) as SpocItem[];
}

export default function FollowUpSheetCard({
  params,
  period,
  openDrawer,
}: {
  params: SpocReportParams;
  period: string;
  openDrawer: (c: DrawerContent) => void;
}) {
  const [sheet, setSheet] = useState<FollowUpSheet | null>(null);
  const [loading, setLoading] = useState(false);
  const [downloading, setDownloading] = useState(false);
  // Service split: rows opened one by one with the arrow, or all with the switch
  const [splitAll, setSplitAll] = useState(false);
  const [opened, setOpened] = useState<Set<string>>(new Set());
  const isOpen = (key: string) => splitAll || opened.has(key);
  const toggleRow = (key: string) => {
    if (splitAll) {
      // Switching one row off while "all" is on: keep the others open
      const all = new Set<string>();
      sheet?.leads.rows.forEach((r) => all.add(`Leads:${r.name}`));
      sheet?.enrollments.rows.forEach((r) => all.add(`Enrollments:${r.name}`));
      all.add('Leads:Total'); all.add('Enrollments:Total');
      all.delete(key);
      setSplitAll(false);
      setOpened(all);
      return;
    }
    setOpened((o) => { const n = new Set(o); if (n.has(key)) n.delete(key); else n.add(key); return n; });
  };

  useEffect(() => {
    let alive = true;
    setLoading(true);
    api.get<FollowUpSheet>('/dashboard/follow-up-sheet', {
      params: { start: params.start, end: params.end, ...(params.user_id ? { user_id: params.user_id } : {}) },
    })
      .then((r) => { if (alive) setSheet(r.data); })
      .catch((e) => { if (alive) toast.error(errorDetail(e, 'Failed to load the Follow-up Sheet')); })
      .finally(() => { if (alive) setLoading(false); });
    return () => { alive = false; };
  }, [params.start, params.end, params.user_id]);

  const download = async () => {
    setDownloading(true);
    try {
      const res = await api.get('/dashboard/follow-up-sheet/export', {
        params: { start: params.start, end: params.end, ...(params.user_id ? { user_id: params.user_id } : {}) },
        responseType: 'blob',
      });
      const url = window.URL.createObjectURL(new Blob([res.data]));
      const link = document.createElement('a');
      link.href = url;
      link.setAttribute('download', `follow_up_sheet_${params.start}_${params.end}.xlsx`);
      document.body.appendChild(link);
      link.click();
      link.remove();
      window.URL.revokeObjectURL(url);
    } catch (e) {
      toast.error(errorDetail(e, 'Failed to download the Follow-up Sheet'));
    } finally {
      setDownloading(false);
    }
  };

  const open = (who: string, items: SheetItem[], bucket: Bucket, actioned: boolean | null, kind: string, svc?: string) => {
    const list = items.filter((i) => i.bucket === bucket && (actioned === null || i.actioned === actioned)
      && (!svc || (i.service_group || NO_SERVICE) === svc));
    openDrawer({
      kind: 'items',
      title: `${who} · ${kind}${svc ? ` · ${svc}` : ''} · ${BUCKET_LABEL[bucket]}${actioned ? ' · actioned' : ''} (${list.length})`,
      sub: `${period}. Actioned = done within these dates.`,
      items: toSpocItems(list),
    });
  };

  const num = (v: number, onClick: () => void, tone?: string) => (
    v ? (
      <Button size="small" onClick={onClick} sx={{ minWidth: 0, fontWeight: 700, ...monoSx, color: tone || C.primary }}>
        {v}
      </Button>
    ) : <Typography component="span" sx={{ ...monoSx, color: 'text.disabled' }}>0</Typography>
  );

  const services = sheet?.services || [];
  const zero = { overdue: [0, 0], due: [0, 0], future: [0, 0], new: [0, 0], other: [0, 0] } as Counts;
  const nameCell = (label: string, key: string, bold: boolean) => (
    <TableCell sx={{ fontWeight: bold ? 600 : 700, whiteSpace: 'nowrap' }}>
      {services.length > 0 && (
        <IconButton size="small" onClick={() => toggleRow(key)} aria-label={`Split ${label} by service`} sx={{ ml: -1, mr: 0.25 }}>
          {isOpen(key) ? <KeyboardArrowDownIcon fontSize="small" /> : <KeyboardArrowRightIcon fontSize="small" />}
        </IconButton>
      )}
      {label}
    </TableCell>
  );
  // One row of numbers; onClick null = plain numbers (Total rows)
  const cells = (cs: Counts, isLead: boolean, onClick: ((b: Bucket, act: boolean | null) => void) | null) => {
    const cell = (k: string, v: number, b: Bucket, act: boolean | null, tone?: string) => (
      <TableCell key={k} align="center" sx={onClick ? undefined : monoSx}>
        {onClick ? num(v, () => onClick(b, act), tone) : v}
      </TableCell>
    );
    return [
      ...(['overdue', 'due', 'future'] as Bucket[]).flatMap((b) => [
        cell(`${b}t`, cs[b][0], b, null), cell(`${b}a`, cs[b][1], b, true, C.ok),
      ]),
      ...(isLead ? [cell('nt', cs.new[0], 'new', null), cell('na', cs.new[1], 'new', true, C.ok)] : []),
      cell('ot', cs.other[0], 'other', null),
    ];
  };

  const head = { fontWeight: 700, fontSize: '0.75rem', bgcolor: C.sunk, textAlign: 'center' as const, whiteSpace: 'nowrap' as const };
  const table = (part: SheetPart, kind: string, whoLabel: string, isLead: boolean) => (
    <Box sx={{ overflowX: 'auto', border: `1px solid ${C.line}`, borderRadius: 2.5 }}>
      <Table size="small" sx={{ minWidth: isLead ? 1000 : 860 }}>
        <TableHead>
          <TableRow>
            <TableCell rowSpan={2} sx={{ ...head, textAlign: 'left' }}>{whoLabel}</TableCell>
            <TableCell colSpan={2} sx={head}>Overdue</TableCell>
            <TableCell colSpan={2} sx={head}>Due</TableCell>
            <TableCell colSpan={2} sx={head}>Future (1 week: {sheet && `${d(sheet.future_from)}–${d(sheet.future_to)}`})</TableCell>
            {isLead && <TableCell colSpan={2} sx={{ ...head, bgcolor: C.okSoft }}>New leads assigned</TableCell>}
            <TableCell sx={{ ...head, bgcolor: C.okSoft }}>{isLead ? 'Other leads worked' : 'Other customers worked'}</TableCell>
          </TableRow>
          <TableRow>
            {['Total Overdue', 'Actioned Overdue', 'Total Due', 'Actioned Due', 'Total Future', 'Actioned Future'].map((h) => (
              <TableCell key={h} sx={head}>{h}</TableCell>
            ))}
            {isLead && <TableCell sx={{ ...head, bgcolor: C.okSoft }}>Total New</TableCell>}
            {isLead && <TableCell sx={{ ...head, bgcolor: C.okSoft }}>Actioned New</TableCell>}
            <TableCell sx={{ ...head, bgcolor: C.okSoft }}>Worked on, not due</TableCell>
          </TableRow>
        </TableHead>
        <TableBody>
          {part.rows.length === 0 ? (
            <TableRow><TableCell colSpan={isLead ? 10 : 8} sx={{ color: 'text.secondary', textAlign: 'center' }}>Nothing in these dates.</TableCell></TableRow>
          ) : part.rows.map((r) => {
            const key = `${kind}:${r.name}`;
            return [
              <TableRow key={key} hover>
                {nameCell(r.name, key, true)}
                {cells(r.counts, isLead, (b, act) => open(r.name, r.items, b, act, kind))}
              </TableRow>,
              ...(isOpen(key) ? services.map((svc) => (
                <TableRow key={`${key}:${svc}`} sx={{ '& td': { bgcolor: '#fcfcfd', fontSize: '0.8rem' } }}>
                  <TableCell sx={{ pl: 5, color: 'text.secondary' }}>{svc}</TableCell>
                  {cells(r.by_service?.[svc] || zero, isLead, (b, act) => open(r.name, r.items, b, act, kind, svc))}
                </TableRow>
              )) : []),
            ];
          })}
          {part.rows.length > 1 && [
            <TableRow key="total" sx={{ '& td': { fontWeight: 700, bgcolor: C.sunk } }}>
              {nameCell('Total', `${kind}:Total`, false)}
              {cells(part.totals, isLead, null)}
            </TableRow>,
            ...(isOpen(`${kind}:Total`) ? services.map((svc) => (
              <TableRow key={`total:${svc}`} sx={{ '& td': { bgcolor: C.sunk, fontSize: '0.8rem' } }}>
                <TableCell sx={{ pl: 5, color: 'text.secondary' }}>{svc}</TableCell>
                {cells(part.totals_by_service?.[svc] || zero, isLead, null)}
              </TableRow>
            )) : []),
          ]}
        </TableBody>
      </Table>
    </Box>
  );

  return (
    <SectionCard
      title="Follow-up & SPOC Sheet"
      action={
        <Box sx={{ display: 'flex', alignItems: 'center', gap: 1, flexWrap: 'wrap' }}>
        <FormControlLabel
          control={<Switch size="small" checked={splitAll} onChange={(e) => { setSplitAll(e.target.checked); setOpened(new Set()); }} />}
          label={<Typography variant="body2" sx={{ fontWeight: 600 }}>Split by service</Typography>}
          sx={{ mr: 0.5 }}
        />
        <Button
          variant="outlined"
          size="small"
          onClick={download}
          disabled={downloading || !sheet}
          startIcon={downloading ? <CircularProgress size={14} /> : <DownloadIcon />}
          sx={{ textTransform: 'none', fontWeight: 600 }}
        >
          Download
        </Button>
        </Box>
      }
      subtitle={<>Per SPOC for {period}: follow-ups that were overdue, due, or due in the next 7 days, and how many were actioned <b>within these dates</b>. Click any number for the list.</>}
    >
      {loading && !sheet ? (
        <Box sx={{ display: 'flex', justifyContent: 'center', py: 3 }}><CircularProgress size={24} /></Box>
      ) : sheet && (
        <Box sx={{ display: 'grid', gap: 2, opacity: loading ? 0.6 : 1 }}>
          <Box sx={{ display: 'grid', gap: 1 }}>
            <Typography sx={{ fontWeight: 700 }}>Leads</Typography>
            <Typography variant="caption" color="text.secondary">
              Only leads in Follow up-In Process or Follow up-No Response. Overdue = follow-up date before the start date; Due = within the dates;
              Future = the 7 days after. Actioned = status changed, call added, remark added or follow-up date changed within the dates.
              New leads assigned = leads given to the SPOC within the dates (any status). Worked on, not due = other leads someone acted on within the dates.
            </Typography>
            {table(sheet.leads, 'Leads', 'SPOC Name', true)}
          </Box>
          <Box sx={{ display: 'grid', gap: 1 }}>
            <Typography sx={{ fontWeight: 700 }}>Enrollments</Typography>
            <Typography variant="caption" color="text.secondary">
              Customers with an active care journey, counted once each in their most urgent bucket, using the Next Follow-up Due date and care steps.
              Actioned = call / follow-up logged, care step done / skipped / rescheduled, next date or remarks changed, journey paused / stopped, or DNC within the dates.
            </Typography>
            {table(sheet.enrollments, 'Enrollments', 'Nurture Buddy', false)}
          </Box>
        </Box>
      )}
    </SectionCard>
  );
}
