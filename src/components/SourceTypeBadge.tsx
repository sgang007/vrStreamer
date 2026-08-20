import React from 'react';
import { useTheme } from '@mui/material/styles';
import Chip from '@mui/material/Chip';

export type SourceType = 'video' | 'article' | 'podcast' | 'image' | 'other';

interface SourceTypeBadgeProps {
  type: SourceType;
}

const sourceTypeLabels: Record<SourceType, string> = {
  video: 'Video',
  article: 'Article',
  podcast: 'Podcast',
  image: 'Image',
  other: 'Other',
};

export const SourceTypeBadge: React.FC<SourceTypeBadgeProps> = ({ type }) => {
  const theme = useTheme();

  // Use theme palette to assign distinct colors for badges
  const colorMap: Record<SourceType, 'primary' | 'secondary' | 'success' | 'warning' | 'info'> = {
    video: 'primary',
    article: 'secondary',
    podcast: 'success',
    image: 'warning',
    other: 'info',
  };

  return (
    <Chip
      label={sourceTypeLabels[type]}
      color={colorMap[type]}
      size="small"
      aria-label={`${sourceTypeLabels[type]} source type badge`}
      sx={{ fontWeight: 'medium' }}
    />
  );
};
