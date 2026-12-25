import type { Config } from 'tailwindcss';

const config: Config = {
  content: ['./index.html', './src/**/*.{ts,tsx}'],
  darkMode: ['selector', '[data-theme="dark"]'],
  theme: {
    extend: {
      fontFamily: {
        sans: [
          '"Geist"',
          '"Inter"',
          '"HarmonyOS Sans SC"',
          '"PingFang SC"',
          '"Microsoft YaHei UI"',
          '"Noto Sans SC"',
          'system-ui',
          '-apple-system',
          'sans-serif',
        ],
        mono: [
          '"JetBrains Mono"',
          '"Geist Mono"',
          '"SF Mono"',
          '"Cascadia Mono"',
          'ui-monospace',
          'SFMono-Regular',
          'Menlo',
          'monospace',
        ],
      },
      colors: {
        mx: {
          canvas: 'rgb(var(--mx-bg-canvas-rgb) / <alpha-value>)',
          shell: 'rgb(var(--mx-bg-shell-rgb) / <alpha-value>)',
          surface: 'rgb(var(--mx-surface-rgb) / <alpha-value>)',
          raised: 'rgb(var(--mx-surface-raised-rgb) / <alpha-value>)',
          inset: 'rgb(var(--mx-surface-inset-rgb) / <alpha-value>)',
          accent: 'rgb(var(--mx-accent-rgb) / <alpha-value>)',
          ok: 'rgb(var(--mx-ok-rgb) / <alpha-value>)',
          warn: 'rgb(var(--mx-warn-rgb) / <alpha-value>)',
          crit: 'rgb(var(--mx-crit-rgb) / <alpha-value>)',
          sleep: 'rgb(var(--mx-sleep-rgb) / <alpha-value>)',
        },
      },
    },
  },
  plugins: [],
};

export default config;
