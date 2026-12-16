import type { SVGProps } from "react";

type IconProps = SVGProps<SVGSVGElement> & { size?: number };

function base({ size = 18, ...props }: IconProps) {
  return {
    width: size,
    height: size,
    viewBox: "0 0 24 24",
    fill: "none",
    stroke: "currentColor",
    strokeWidth: 1.8,
    strokeLinecap: "round" as const,
    strokeLinejoin: "round" as const,
    "aria-hidden": true,
    ...props,
  };
}

export function BrandGlyph({ size = 28, ...props }: IconProps) {
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 48 48"
      fill="none"
      aria-hidden="true"
      {...props}
    >
      <g transform="translate(24 24)">
        {[0, 60, 120, 180, 240, 300].map((deg) => (
          <ellipse
            key={deg}
            cx="0"
            cy="-11.5"
            rx="6.7"
            ry="11"
            transform={`rotate(${deg})`}
            stroke="currentColor"
            strokeWidth="2.4"
            opacity="0.9"
          />
        ))}
        <circle r="5" fill="url(#brandCore)" />
        <circle r="15.5" stroke="currentColor" strokeWidth="1" opacity="0.22" />
      </g>
      <defs>
        <radialGradient id="brandCore" cx="50%" cy="40%" r="65%">
          <stop offset="0%" stopColor="#ffe6a6" />
          <stop offset="55%" stopColor="#ff8b63" />
          <stop offset="100%" stopColor="#ff6f51" />
        </radialGradient>
      </defs>
    </svg>
  );
}

export function CursorIcon(props: IconProps) {
  return (
    <svg {...base(props)}>
      <path d="M5 3.5 19 11l-6.1 1.8L9.4 19 5 3.5Z" />
      <path d="m13.4 13 4.1 6.4" />
    </svg>
  );
}
export function KeyboardIcon(props: IconProps) {
  return (
    <svg {...base(props)}>
      <rect x="2.5" y="6" width="19" height="12" rx="2.5" />
      <path d="M6.5 10h.01M10 10h.01M13.5 10h.01M17 10h.01M8 14h8" />
    </svg>
  );
}
export function WindowIcon(props: IconProps) {
  return (
    <svg {...base(props)}>
      <rect x="3" y="4.5" width="18" height="15" rx="2.5" />
      <path d="M3 9h18M7 6.8h.01M10 6.8h.01" />
    </svg>
  );
}
export function ScrollIcon(props: IconProps) {
  return (
    <svg {...base(props)}>
      <rect x="8" y="3" width="8" height="18" rx="4" />
      <path d="M12 7v4" />
    </svg>
  );
}
export function TimerIcon(props: IconProps) {
  return (
    <svg {...base(props)}>
      <circle cx="12" cy="13" r="8" />
      <path d="M12 9v4l2.5 2M9.5 2.5h5" />
    </svg>
  );
}
export function MessageIcon(props: IconProps) {
  return (
    <svg {...base(props)}>
      <path d="M4 5.5h16v10.8H9.2L4 20V5.5Z" />
      <path d="M8 9.2h8M8 12.5h5" />
    </svg>
  );
}
export function SparkleIcon(props: IconProps) {
  return (
    <svg {...base(props)}>
      <path d="M12 2.8c.7 4.7 2.5 6.5 7.2 7.2-4.7.7-6.5 2.5-7.2 7.2-.7-4.7-2.5-6.5-7.2-7.2 4.7-.7 6.5-2.5 7.2-7.2Z" />
      <path d="M18.6 15.3c.3 1.9 1 2.6 2.9 2.9-1.9.3-2.6 1-2.9 2.9-.3-1.9-1-2.6-2.9-2.9 1.9-.3 2.6-1 2.9-2.9Z" />
    </svg>
  );
}
export function EyeIcon(props: IconProps) {
  return (
    <svg {...base(props)}>
      <path d="M2.8 12s3.3-6.2 9.2-6.2S21.2 12 21.2 12s-3.3 6.2-9.2 6.2S2.8 12 2.8 12Z" />
      <circle cx="12" cy="12" r="2.7" />
    </svg>
  );
}
export function ShieldIcon(props: IconProps) {
  return (
    <svg {...base(props)}>
      <path d="M12 3 5 5.8v5.5c0 4.2 2.8 7.6 7 9.7 4.2-2.1 7-5.5 7-9.7V5.8L12 3Z" />
      <path d="M9.3 12.2 11 14l3.8-4" />
    </svg>
  );
}
export function AlertIcon(props: IconProps) {
  return (
    <svg {...base(props)}>
      <path d="M12 3.8 21 19.5H3L12 3.8Z" />
      <path d="M12 9.5v4.7M12 17h.01" />
    </svg>
  );
}
export function CheckIcon(props: IconProps) {
  return (
    <svg {...base(props)}>
      <path d="m5 12.5 4.4 4.4L19 6.6" />
    </svg>
  );
}
export function PauseIcon(props: IconProps) {
  return (
    <svg {...base(props)}>
      <path d="M8.5 5v14M15.5 5v14" />
    </svg>
  );
}
export function SquareIcon(props: IconProps) {
  return (
    <svg {...base(props)}>
      <rect x="5.5" y="5.5" width="13" height="13" rx="2.2" fill="currentColor" stroke="none" />
    </svg>
  );
}
export function HandIcon(props: IconProps) {
  return (
    <svg {...base(props)}>
      <path d="M8.5 12V6.4a1.4 1.4 0 0 1 2.8 0V10m0-5.2a1.4 1.4 0 0 1 2.8 0V10m0-3.8a1.4 1.4 0 0 1 2.8 0v6.2c0 3.9-2.3 7.1-5.8 7.1-2.5 0-4.2-1.2-5.7-4.1l-1.9-3.6a1.4 1.4 0 0 1 2.4-1.4l1.6 1.8" />
    </svg>
  );
}
export function VolumeIcon(props: IconProps) {
  return (
    <svg {...base(props)}>
      <path d="M4 9.5h4l4.5-4v13L8 14.5H4v-5Z" />
      <path d="M16 9a4.5 4.5 0 0 1 0 6M18.8 6.5a8 8 0 0 1 0 11" />
    </svg>
  );
}
export function ArrowUpIcon(props: IconProps) {
  return (
    <svg {...base(props)}>
      <path d="M12 19V5M6 11l6-6 6 6" />
    </svg>
  );
}
export function SteerIcon(props: IconProps) {
  return (
    <svg {...base(props)}>
      <path d="M4 6h9a5 5 0 0 1 5 5v7" />
      <path d="m13.5 14.5 4.5 4 4.5-4" />
    </svg>
  );
}
export function FlagIcon(props: IconProps) {
  return (
    <svg {...base(props)}>
      <path d="M5 21V4M5 5h11l-2 4 2 4H5" />
    </svg>
  );
}
export function WifiIcon(props: IconProps) {
  return (
    <svg {...base(props)}>
      <path d="M3.5 9.2a13.4 13.4 0 0 1 17 0M6.6 12.5a8.6 8.6 0 0 1 10.8 0M9.7 15.7a4 4 0 0 1 4.6 0" />
      <circle cx="12" cy="19" r="0.9" fill="currentColor" stroke="none" />
    </svg>
  );
}
export function WifiOffIcon(props: IconProps) {
  return (
    <svg {...base(props)}>
      <path d="M4 4l16 16M8.2 8.3a13.7 13.7 0 0 1 12.3.9M6.6 12.5a8.7 8.7 0 0 1 4.2-1.7M9.7 15.7a4 4 0 0 1 4.6 0" />
      <circle cx="12" cy="19" r="0.9" fill="currentColor" stroke="none" />
    </svg>
  );
}
export function XIcon(props: IconProps) {
  return (
    <svg {...base(props)}>
      <path d="M6 6l12 12M18 6 6 18" />
    </svg>
  );
}

export function ActionGlyph({ name, size = 16 }: { name: string; size?: number }) {
  const map: Record<string, React.ComponentType<IconProps>> = {
    cursor: CursorIcon,
    eye: EyeIcon,
    keyboard: KeyboardIcon,
    window: WindowIcon,
    scroll: ScrollIcon,
    timer: TimerIcon,
    message: MessageIcon,
    sparkle: SparkleIcon,
    shield: ShieldIcon,
    alert: AlertIcon,
    check: CheckIcon,
    pause: PauseIcon,
    square: SquareIcon,
    hand: HandIcon,
    volume: VolumeIcon,
    flag: FlagIcon,
    steer: SteerIcon,
    danger: AlertIcon,
  };
  const Icon = map[name] || SparkleIcon;
  return <Icon size={size} />;
}
