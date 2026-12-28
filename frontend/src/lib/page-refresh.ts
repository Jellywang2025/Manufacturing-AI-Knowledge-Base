import { createContext } from 'react';

export const RefreshPageContext = createContext<(() => void) | undefined>(undefined);
