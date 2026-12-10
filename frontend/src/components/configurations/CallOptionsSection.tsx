import { useCallback, useEffect, useState } from 'react';
import {
  Alert,
  Box,
  Button,
  Chip,
  CircularProgress,
  IconButton,
  Paper,
  Stack,
  TextField,
  Tooltip,
  Typography,
} from '@mui/material';
import AddIcon from '@mui/icons-material/Add';
import DeleteOutlineIcon from '@mui/icons-material/DeleteOutline';
import ArrowUpwardIcon from '@mui/icons-material/ArrowUpward';
import ArrowDownwardIcon from '@mui/icons-material/ArrowDownward';
import SaveIcon from '@mui/icons-material/Save';
import { toast } from 'react-toastify';
import api from '../../services/api';

interface Item {
  label: string;
  builtin: boolean;
  used: number;
}
type Field = 'call_outcomes' | 'not_connected_reasons';
type Lists = Record<Field, { title: string; items: Item[] }>;

const HINT: Record<Field, string> = {
  call_outcomes: 'Shown when the call was Connected.',
  not_connected_reasons: 'Shown when the call was Not connected.',
};

const errDetail = (e: unknown, fallback: string) =>
  (e as { response?: { data?: { detail?: string } } })?.response?.data?.detail || fallback;

/** Super Admin: the Log a call lists. Built-in values are locked (the system
 *  relies on them); added values can be renamed, reordered or removed. */
export default function CallOptionsSection() {
  const [lists, setLists] = useState<Lists | null>(null);
  const [drafts, setDrafts] = useState<Record<Field, Item[]>>({ call_outcomes: [], not_connected_reasons: [] });
  const [dirty, setDirty] = useState<Record<Field, boolean>>({ call_outcomes: false, not_connected_reasons: false });
  const [adding, setAdding] = useState<Record<Field, string>>({ call_outcomes: '', not_connected_reasons: '' });
  const [busy, setBusy] = useState<Field | null>(null);

  const apply = (data: Lists) => {
    setLists(data);
    setDrafts({ call_outcomes: data.call_outcomes.items, not_connected_reasons: data.not_connected_reasons.items });
    setDirty({ call_outcomes: false, not_connected_reasons: false });
  };

  const load = useCallback(async () => {
    try {
      const { data } = await api.get('/enrollments/journey-state/call-options');
      apply(data);
    } catch (e) {
      toast.error(errDetail(e, 'Failed to load the call options'));
    }
  }, []);

  useEffect(() => {
    load();
  }, [load]);

  const edit = (f: Field, items: Item[]) => {
    setDrafts((d) => ({ ...d, [f]: items }));
    setDirty((d) => ({ ...d, [f]: true }));
  };

  const move = (f: Field, i: number, by: number) => {
    const items = [...drafts[f]];
    const j = i + by;
    if (j < 0 || j >= items.length) return;
    [items[i], items[j]] = [items[j], items[i]];
    edit(f, items);
  };

  const add = (f: Field) => {
    const v = adding[f].trim().replace(/\s+/g, ' ');
    if (!v) return;
    if (drafts[f].some((x) => x.label.toLowerCase() === v.toLowerCase())) {
      toast.error('That option already exists');
      return;
    }
    // New options go before "Others", which always stays last
    const items = [...drafts[f]];
    const others = items.findIndex((x) => x.label === 'Others');
    items.splice(others >= 0 ? others : items.length, 0, { label: v, builtin: false, used: 0 });
    edit(f, items);
    setAdding((a) => ({ ...a, [f]: '' }));
  };

  const save = async (f: Field) => {
    setBusy(f);
    try {
      const { data } = await api.put(`/enrollments/journey-state/call-options/${f}`, {
        items: drafts[f].map((x) => x.label),
      });
      apply(data);
      toast.success('Saved');
    } catch (e) {
      toast.error(errDetail(e, 'Failed to save'));
    } finally {
      setBusy(null);
    }
  };

  if (!lists) {
    return (
      <Box sx={{ py: 4, textAlign: 'center' }}>
        <CircularProgress size={24} />
      </Box>
    );
  }

  return (
    <Paper variant="outlined" sx={{ p: 2, borderRadius: 2, mt: 3 }}>
      <Typography variant="subtitle1" sx={{ fontWeight: 700 }}>
        Log a call options
      </Typography>
      <Typography variant="body2" color="text.secondary" sx={{ mb: 2 }}>
        The choices SPOCs see in the Log a call form on an enrollment. <b>Built-in</b> options can't be renamed or
        removed because the CRM relies on them ("Asked for call back" needs a next date, "Others" needs a description).
        You can add your own, reorder them, and rename or remove the ones you added. Past calls keep the text they were
        saved with.
      </Typography>
      <Stack direction={{ xs: 'column', md: 'row' }} spacing={2}>
        {(Object.keys(HINT) as Field[]).map((f) => (
          <Paper key={f} variant="outlined" sx={{ p: 1.5, borderRadius: 2, flex: 1, minWidth: 0 }}>
            <Typography variant="subtitle2" sx={{ fontWeight: 700 }}>
              {lists[f].title}
            </Typography>
            <Typography variant="caption" color="text.secondary">
              {HINT[f]}
            </Typography>
            <Stack spacing={0.75} sx={{ mt: 1 }}>
              {drafts[f].map((it, i) => (
                <Stack key={`${i}-${it.builtin ? it.label : 'x'}`} direction="row" spacing={0.5} alignItems="center">
                  <TextField
                    size="small"
                    value={it.label}
                    disabled={it.builtin}
                    onChange={(e) => {
                      const items = [...drafts[f]];
                      items[i] = { ...it, label: e.target.value };
                      edit(f, items);
                    }}
                    sx={{ flex: 1 }}
                  />
                  {it.builtin && <Chip size="small" label="Built-in" />}
                  {it.used > 0 && (
                    <Tooltip title="Calls logged with this option">
                      <Chip size="small" variant="outlined" label={it.used} />
                    </Tooltip>
                  )}
                  <IconButton size="small" onClick={() => move(f, i, -1)} disabled={i === 0 || it.label === 'Others'}>
                    <ArrowUpwardIcon fontSize="small" />
                  </IconButton>
                  <IconButton
                    size="small"
                    onClick={() => move(f, i, 1)}
                    disabled={i === drafts[f].length - 1 || it.label === 'Others' || drafts[f][i + 1]?.label === 'Others'}
                  >
                    <ArrowDownwardIcon fontSize="small" />
                  </IconButton>
                  <Tooltip title={it.builtin ? 'Built-in options can’t be removed' : 'Remove'}>
                    <span>
                      <IconButton
                        size="small"
                        disabled={it.builtin}
                        onClick={() => edit(f, drafts[f].filter((_, k) => k !== i))}
                      >
                        <DeleteOutlineIcon fontSize="small" color={it.builtin ? 'disabled' : 'error'} />
                      </IconButton>
                    </span>
                  </Tooltip>
                </Stack>
              ))}
            </Stack>
            <Stack direction="row" spacing={1} sx={{ mt: 1.5 }}>
              <TextField
                size="small"
                placeholder="New option"
                value={adding[f]}
                onChange={(e) => setAdding((a) => ({ ...a, [f]: e.target.value }))}
                onKeyDown={(e) => e.key === 'Enter' && add(f)}
                sx={{ flex: 1 }}
              />
              <Button size="small" startIcon={<AddIcon />} onClick={() => add(f)}>
                Add
              </Button>
            </Stack>
            {dirty[f] && (
              <Alert
                severity="info"
                sx={{ mt: 1.5 }}
                action={
                  <Button size="small" startIcon={<SaveIcon />} onClick={() => save(f)} disabled={busy === f}>
                    {busy === f ? 'Saving…' : 'Save'}
                  </Button>
                }
              >
                Unsaved changes
              </Alert>
            )}
          </Paper>
        ))}
      </Stack>
    </Paper>
  );
}
