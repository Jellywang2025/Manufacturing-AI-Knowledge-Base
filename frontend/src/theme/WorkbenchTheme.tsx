import { StyleProvider } from '@ant-design/cssinjs';
import { App, ConfigProvider, type ThemeConfig } from 'antd';
import zhCN from 'antd/locale/zh_CN';
import type { ReactNode } from 'react';
import { proTableSearchTransformer } from './pro-table-transformer';

const theme: ThemeConfig = {
  token: {
    colorPrimary: '#1D4ED8', colorText: '#334155', colorTextHeading: '#0F172A', colorTextSecondary: '#475569',
    colorTextTertiary: '#64748B', colorBorder: '#E5EAF0', colorBorderSecondary: '#F1F5F9',
    colorBgLayout: '#F6F8FA', colorBgContainer: '#FFFFFF', colorError: '#DC2626', colorWarning: '#B45309',
    colorSuccess: '#059669', colorPrimaryBg: '#EFF6FF', borderRadius: 6, fontSize: 13, lineHeight: 1.68,
    fontFamily: "'PingFang SC', 'Microsoft YaHei UI', system-ui, sans-serif",
    fontWeightStrong: 500,
  },
  components: {
    Table: { headerBg: '#FAFBFD', headerColor: '#64748B' },
    Menu: { itemSelectedBg: '#EFF6FF', itemSelectedColor: '#1D4ED8' },
  },
};

export function WorkbenchTheme({ children }: { children: ReactNode }) {
  return <StyleProvider layer transformers={[proTableSearchTransformer]}>
    <ConfigProvider locale={zhCN} button={{ autoInsertSpace: false }} theme={theme}><App>{children}</App></ConfigProvider>
  </StyleProvider>;
}
