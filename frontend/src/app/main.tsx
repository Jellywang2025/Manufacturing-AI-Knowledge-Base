import '@ant-design/v5-patch-for-react-19';
import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';
import { createBrowserRouter, RouterProvider } from 'react-router-dom';
import { App } from './App';
import { WorkbenchNavigationProvider } from '../lib/workbench-navigation';
import '../styles/index.css';

const router = createBrowserRouter([{
  path: '*', element: <WorkbenchNavigationProvider><App /></WorkbenchNavigationProvider>,
}]);
createRoot(document.getElementById('root')!).render(<StrictMode><RouterProvider router={router} /></StrictMode>);
