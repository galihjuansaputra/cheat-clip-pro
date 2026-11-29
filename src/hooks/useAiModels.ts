import { useState, useEffect, useCallback, useRef } from 'react';
import { resilientFetch } from '../utils/api';

export type CustomModelTestStatus = 'idle' | 'testing' | 'success' | 'error';

interface UseAiModelsOptions {
  apiKey: string;
  selectedModel: string;
  setSelectedModel: (model: string) => void;
  openRouterKey: string;
  customBaseUrl: string;
  customApiKey: string;
  customModel: string;
}

export function useAiModels({
  apiKey,
  selectedModel,
  setSelectedModel,
  openRouterKey,
  customBaseUrl,
  customApiKey,
  customModel,
}: UseAiModelsOptions) {
  const [availableModels, setAvailableModels] = useState<string[]>([]);
  const [loadingModels, setLoadingModels] = useState(false);
  const [openRouterModels, setOpenRouterModels] = useState<Array<{
    id: string;
    name: string;
    description?: string;
    context_length?: number;
    recommended?: boolean;
  }>>([]);
  const [loadingOpenRouterModels, setLoadingOpenRouterModels] = useState(false);
  const [customModels, setCustomModels] = useState<string[]>([]);
  const [loadingCustomModels, setLoadingCustomModels] = useState(false);
  const [customModelsError, setCustomModelsError] = useState<string | null>(null);
  const [customModelTestStatus, setCustomModelTestStatus] =
    useState<CustomModelTestStatus>('idle');
  const [customModelTestMessage, setCustomModelTestMessage] = useState('');
  const customScanRequestRef = useRef(0);
  const customTestRequestRef = useRef(0);

  // Fetch available AI models when API key is detected/entered
  useEffect(() => {
    const fetchModels = async () => {
      const cleanKey = apiKey.trim();
      if (!cleanKey || cleanKey.length < 20 || cleanKey.toLowerCase() === 'mock') {
        setAvailableModels([]);
        return;
      }
      setLoadingModels(true);
      try {
        const res = await resilientFetch('/api/models', {
          headers: {
            'X-Gemini-API-Key': cleanKey,
          },
          maxRetries: 3,
          retryDelay: 800,
          silent: true
        });
        if (res.ok) {
          const data = await res.json();
          if (data.models && data.models.length > 0) {
            setAvailableModels(data.models);
            if (!data.models.includes(selectedModel) || selectedModel.includes('1.5') || selectedModel.includes('1.0')) {
              const fallback = data.models.find((m: string) => m.includes('flash')) || data.models[0] || 'gemini-2.0-flash';
              setSelectedModel(fallback);
              localStorage.setItem('cheat_clip_selected_model', fallback);
            }
          }
        }
      } catch (err) {
        console.error('Failed to retrieve available models:', err);
      } finally {
        setLoadingModels(false);
      }
    };

    const delayDebounce = setTimeout(() => {
      fetchModels();
    }, 600);

    return () => clearTimeout(delayDebounce);
  }, [apiKey, selectedModel, setSelectedModel]);

  // OpenRouter models retrieval
  useEffect(() => {
    let isCancelled = false;
    const fetchOpenRouterModels = async () => {
      setLoadingOpenRouterModels(true);
      try {
        const cleanKey = openRouterKey.trim();
        const res = await resilientFetch('/api/openrouter-models', {
          headers: cleanKey ? {
            'X-OpenRouter-API-Key': cleanKey,
            'Authorization': `Bearer ${cleanKey}`
          } : undefined,
          maxRetries: 2,
          retryDelay: 800,
          silent: true
        });
        if (res.ok && !isCancelled) {
          const data = await res.json();
          if (data.models && Array.isArray(data.models) && data.models.length > 0) {
            setOpenRouterModels(data.models);
          }
        }
      } catch (err) {
        console.error('Failed to retrieve OpenRouter models:', err);
      } finally {
        if (!isCancelled) setLoadingOpenRouterModels(false);
      }
    };

    fetchOpenRouterModels();
    return () => {
      isCancelled = true;
    };
  }, [openRouterKey]);

  // Manual scan for OpenAI-compatible /models
  const fetchCustomModels = useCallback(async () => {
    const baseUrl = customBaseUrl.trim();
    if (!baseUrl) {
      setCustomModels([]);
      setCustomModelsError('Base URL is required to fetch models.');
      return;
    }

    const requestId = ++customScanRequestRef.current;
    setLoadingCustomModels(true);
    setCustomModelsError(null);
    customTestRequestRef.current += 1;
    setCustomModelTestStatus('idle');
    setCustomModelTestMessage('');

    try {
      const params = new URLSearchParams({ base_url: baseUrl });
      const cleanKey = customApiKey.trim();
      const res = await resilientFetch(`/api/custom-models?${params.toString()}`, {
        headers: cleanKey ? { 'X-Custom-API-Key': cleanKey } : undefined,
        maxRetries: 0,
        silent: true
      });
      const data = await res.json().catch(() => ({}));
      if (requestId !== customScanRequestRef.current) return;

      if (!res.ok) {
        const detail = typeof data?.detail === 'string' ? data.detail : `HTTP ${res.status}`;
        setCustomModels([]);
        setCustomModelsError(detail);
        return;
      }

      const models: string[] = Array.isArray(data?.models)
        ? data.models.filter((m: unknown): m is string => typeof m === 'string' && m.trim().length > 0)
        : [];
      setCustomModels(models);
      setCustomModelsError(null);
    } catch (err) {
      if (requestId !== customScanRequestRef.current) return;
      setCustomModels([]);
      setCustomModelsError(err instanceof Error ? err.message : 'Failed to fetch models.');
    } finally {
      if (requestId === customScanRequestRef.current) {
        setLoadingCustomModels(false);
      }
    }
  }, [customApiKey, customBaseUrl]);

  // Manual ping against the selected OpenAI-compatible model
  const testCustomModel = useCallback(async () => {
    const baseUrl = customBaseUrl.trim();
    const model = customModel.trim();
    if (!baseUrl || !model) {
      setCustomModelTestStatus('error');
      setCustomModelTestMessage('Base URL and Model name are required.');
      return;
    }

    const requestId = ++customTestRequestRef.current;
    setCustomModelTestStatus('testing');
    setCustomModelTestMessage('');

    try {
      const cleanKey = customApiKey.trim();
      const res = await resilientFetch('/api/test-custom-model', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          base_url: baseUrl,
          model,
          ...(cleanKey ? { api_key: cleanKey } : {})
        }),
        maxRetries: 0,
        silent: true
      });
      const data = await res.json().catch(() => ({}));
      if (requestId !== customTestRequestRef.current) return;

      if (res.ok && data?.status === 'ok') {
        setCustomModelTestStatus('success');
        const latency = typeof data.latency_ms === 'number' ? ` (${data.latency_ms} ms)` : '';
        setCustomModelTestMessage(`${data.message || 'Model active'}${latency}`);
      } else {
        setCustomModelTestStatus('error');
        const detail = data?.detail || data?.message || `HTTP ${res.status}`;
        setCustomModelTestMessage(String(detail));
      }
    } catch (err) {
      if (requestId !== customTestRequestRef.current) return;
      setCustomModelTestStatus('error');
      setCustomModelTestMessage(err instanceof Error ? err.message : 'Connection failed.');
    }
  }, [customApiKey, customBaseUrl, customModel]);

  const resetCustomModelTest = useCallback(() => {
    customTestRequestRef.current += 1;
    setCustomModelTestStatus('idle');
    setCustomModelTestMessage('');
  }, []);

  const resetCustomEndpointScan = useCallback(() => {
    customScanRequestRef.current += 1;
    setCustomModels([]);
    setCustomModelsError(null);
    setLoadingCustomModels(false);
    resetCustomModelTest();
  }, [resetCustomModelTest]);

  return {
    availableModels,
    loadingModels,
    openRouterModels,
    loadingOpenRouterModels,
    customModels,
    loadingCustomModels,
    customModelsError,
    fetchCustomModels,
    customModelTestStatus,
    customModelTestMessage,
    testCustomModel,
    resetCustomModelTest,
    resetCustomEndpointScan,
  };
}
