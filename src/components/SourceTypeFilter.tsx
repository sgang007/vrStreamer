import React from 'react';
import { useTheme } from '@mui/material/styles';
import FormControl from '@mui/material/FormControl';
import InputLabel from '@mui/material/InputLabel';
import Select from '@mui/material/Select';
import MenuItem from '@mui/material/MenuItem';
import Checkbox from '@mui/material/Checkbox';
import ListItemText from '@mui/material/ListItemText';
import OutlinedInput from '@mui/material/OutlinedInput';
import { SourceType } from './SourceTypeBadge';

interface SourceTypeFilterProps {
  selectedTypes: SourceType[];
  onChange: (selected: SourceType[]) => void;
  label?: string;
}

const sourceTypeOptions: SourceType[] = ['video', 'article', 'podcast', 'image', 'other'];

export const SourceTypeFilter: React.FC<SourceTypeFilterProps> = ({ selectedTypes, onChange, label = 'Filter by source type' }) => {
  const theme = useTheme();

  const handleChange = (event: React.ChangeEvent<{ value: unknown }>) => {
    const value = event.target.value as SourceType[];
    onChange(value);
  };

  return (
    <FormControl fullWidth variant="outlined" size="small">
      <InputLabel id="source-type-filter-label">{label}</InputLabel>
      <Select
        labelId="source-type-filter-label"
        multiple
        value={selectedTypes}
        onChange={handleChange}
        input={<OutlinedInput label={label} />}
        renderValue={(selected) => (selected as SourceType[]).map(type => type.charAt(0).toUpperCase() + type.slice(1)).join(', ')}
        aria-label={label}
      >
        {sourceTypeOptions.map((type) => (
          <MenuItem key={type} value={type}>
            <Checkbox checked={selectedTypes.indexOf(type) > -1} />
            <ListItemText primary={type.charAt(0).toUpperCase() + type.slice(1)} />
          </MenuItem>
        ))}
      </Select>
    </FormControl>
  );
};
