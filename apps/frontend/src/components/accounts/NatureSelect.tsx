"use client";

import { forwardRef, type SelectHTMLAttributes } from "react";

import { natureOptions } from "@/lib/accountNature";
import { Account } from "@/lib/types";

type NatureSelectProps = SelectHTMLAttributes<HTMLSelectElement> & { accountType: Account["type"] };

/** The "what is this account" choice, limited to what an account of this type can be. */
const NatureSelect = forwardRef<HTMLSelectElement, NatureSelectProps>(function NatureSelect(
  { accountType, ...props },
  ref,
) {
  return (
    <select ref={ref} {...props} className="input w-full">
      <option value="">Not sure yet</option>
      {natureOptions(accountType).map((option) => (
        <option key={option.value} value={option.value}>{option.label}</option>
      ))}
    </select>
  );
});

export default NatureSelect;
