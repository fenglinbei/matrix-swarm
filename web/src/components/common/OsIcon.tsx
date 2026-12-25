import React from 'react';
import type { NodeOs } from '../../types/telemetry';

interface OsIconProps {
  os: NodeOs;
  size?: number;
}

export const OsIcon: React.FC<OsIconProps> = ({ os, size = 12 }) => {
  if (os === 'macos') {
    return (
      <svg
        width={size}
        height={size}
        viewBox="0 0 24 24"
        fill="none"
        stroke="currentColor"
        strokeWidth="1.5"
        strokeLinecap="round"
        strokeLinejoin="round"
      >
        <path d="M12 6.5c1.5-2 3.8-2 5-1.3 1.4.8 2.2 2.4 2 4.3-.3 3.2-2.6 8.5-5 8.5-1.1 0-1.6-.7-2.6-.7s-1.6.7-2.6.7c-2.4 0-4.7-5.3-5-8.5-.2-1.9.6-3.5 2-4.3 1.2-.7 3.5-.7 5 1.3Z" />
        <path d="M12 6c0-1.8 1.2-3.2 2.8-3.5" />
      </svg>
    );
  }
  if (os === 'windows') {
    return (
      <svg
        width={size}
        height={size}
        viewBox="0 0 24 24"
        fill="none"
        stroke="currentColor"
        strokeWidth="1.5"
        strokeLinecap="round"
        strokeLinejoin="round"
      >
        <rect x="3" y="3" width="8" height="8" rx="1" />
        <rect x="13" y="3" width="8" height="8" rx="1" />
        <rect x="3" y="13" width="8" height="8" rx="1" />
        <rect x="13" y="13" width="8" height="8" rx="1" />
      </svg>
    );
  }
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.5"
      strokeLinecap="round"
      strokeLinejoin="round"
    >
      <rect x="3" y="4" width="18" height="16" rx="2" />
      <path d="M7 9l3 3-3 3" />
      <path d="M13 15h4" />
    </svg>
  );
};
