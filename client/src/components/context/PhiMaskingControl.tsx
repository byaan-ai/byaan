import React, { useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { ShieldCheck } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select';
import { ApiService, type PhiMaskingMode, type PhiMaskingSettings } from '@/services/api';
import { showToast } from '@/utils/toast';

const MODES: Record<PhiMaskingMode, { label: string; description: string }> = {
  off: { label: 'Off', description: 'Query results reach the model unchanged.' },
  smart: {
    label: 'Smart',
    description: 'Removes names, birth dates, addresses, contact details and ID numbers. Keeps the rest of each note.',
  },
  strict: { label: 'Strict', description: 'Removes those fields and hides all free text.' },
};

interface PhiMaskingControlProps {
  datasourceId: string;
  canEdit: boolean;
}

export const PhiMaskingControl: React.FC<PhiMaskingControlProps> = ({ datasourceId, canEdit }) => {
  const queryClient = useQueryClient();
  const queryKey = ['phi-masking', datasourceId];
  const [draftTerms, setDraftTerms] = useState<string | null>(null);

  const { data: settings, isError } = useQuery({
    queryKey,
    queryFn: async () => (await ApiService.getPhiMasking(datasourceId)).data,
  });

  const save = useMutation({
    mutationFn: async (next: PhiMaskingSettings) => (await ApiService.updatePhiMasking(datasourceId, next)).data,
    onSuccess: (saved) => {
      queryClient.setQueryData(queryKey, saved);
      setDraftTerms(null);
      showToast.success(saved ? `Remove PII: ${MODES[saved.mode].label}` : 'Remove PII setting saved');
    },
    onError: (error: Error) => showToast.error(`Failed to save the Remove PII setting: ${error.message}`),
  });

  if (isError) {
    return <p className="mt-3 text-xs text-red-400">The Remove PII setting could not be loaded.</p>;
  }
  if (!settings) return null;

  const savedTerms = settings.keep_terms.join(', ');
  const terms = draftTerms ?? savedTerms;

  return (
    <div className="mt-3 space-y-2">
      <div className="flex items-center gap-2">
        <ShieldCheck className={`w-3.5 h-3.5 ${settings.mode === 'off' ? 'text-gray-500' : 'text-green-400'}`} />
        <span className="text-xs text-gray-400 flex-1">Remove PII</span>
        <Select
          value={settings.mode}
          onValueChange={(mode) => save.mutate({ ...settings, mode: mode as PhiMaskingMode })}
          disabled={!canEdit || save.isPending}
        >
          <SelectTrigger
            aria-label="Remove PII"
            className="w-28 h-7 text-xs bg-[#1a1a1a] border-gray-700 text-white"
          >
            <SelectValue />
          </SelectTrigger>
          <SelectContent className="bg-[#2a2a2a] border-gray-700">
            {Object.entries(MODES).map(([mode, { label }]) => (
              <SelectItem key={mode} value={mode} className="text-xs text-white hover:bg-[#333333]">
                {label}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
      </div>
      <p className="text-xs text-gray-500">{MODES[settings.mode].description}</p>
      {settings.mode !== 'off' && (
        <p className="text-xs text-gray-500">Reduces exposure of personal data. Not HIPAA de-identification.</p>
      )}
      {settings.mode === 'smart' && canEdit && (
        <form
          className="flex items-center gap-2"
          onSubmit={(event) => {
            event.preventDefault();
            save.mutate({ ...settings, keep_terms: terms.split(',').map((term) => term.trim()).filter(Boolean) });
          }}
        >
          <Input
            aria-label="Words that are never names"
            value={terms}
            onChange={(event) => setDraftTerms(event.target.value)}
            placeholder="Words that are never names, separated by commas"
            className="h-7 text-xs"
          />
          <Button type="submit" size="sm" variant="ghost" disabled={terms === savedTerms || save.isPending} className="h-7 text-xs">
            Save
          </Button>
        </form>
      )}
    </div>
  );
};
