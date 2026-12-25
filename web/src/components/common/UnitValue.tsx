import React from 'react';
import { EM_DASH, THIN_SPACE } from '../../utils/format';

interface UnitValueProps {
  value: string | number | null | undefined;
  unit?: string;
  unitClassName?: string;
}

export const UnitValue: React.FC<UnitValueProps> = ({ value, unit, unitClassName = '' }) => {
  if (value === null || value === undefined || value === EM_DASH) {
    return <span style={{ color: 'var(--mx-text-tertiary)' }}>{EM_DASH}</span>;
  }
  return (
    <>
      {value}
      {unit ? (
        <>
          {THIN_SPACE}
          <span className={`mx-unit ${unitClassName}`}>{unit}</span>
        </>
      ) : null}
    </>
  );
};
