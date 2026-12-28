// Demonstration data for the review screen while the server read models (001 T021 / 002 T008) are pending.
// Built from the design mockup data set; values are illustrative, not current evidence.
export interface DemoProduct {
  part: string;
  notFound?: boolean;
  name?: string;
  desc?: string;
  link?: string;
  uom?: string;
  weight?: string;
  length?: string;
  width?: string;
  height?: string;
  image?: string;
  images?: string;
  datasheets?: number;
  spec?: string[];
  status: Record<string, string>;
}

export const DEMO_PRODUCTS: DemoProduct[] = [
 {
  "part": "DH7503D",
  "name": "H-3000 Deluxe Yard Hydrant with 3/4\" Copper Riser Pipe with Drain Back, 3 ft Bury Depth",
  "desc": "H-3000 Deluxe Yard Hydrant with 3/4\" Copper Riser Pipe with Drain Back, 3 ft Bury Depth This heated yard hydrant ensures year-round water service with advanced self-regulating heating technology. Features Self-Regulating Heat Cable: Adjusts heat output based o",
  "link": "https://www.merrillmfg.com/DH7503D",
  "uom": "Each",
  "weight": "7",
  "length": "42",
  "width": "5",
  "height": "5",
  "image": "DH7501D.jpg",
  "images": "DH7501D_1.jpg",
  "datasheets": 1,
  "spec": [
   "Riser: 3/4\" Copper",
   "Bury Depth: 3 ft",
   "Heating: Self-regulating heat cable",
   "Seals: EPDM quad ring"
  ],
  "status": {
   "link": "auto",
   "uom": "auto",
   "weight": "auto",
   "length": "auto",
   "width": "auto",
   "height": "auto",
   "image": "auto",
   "spec": "auto",
   "name": "done",
   "desc": "done",
   "images": "auto",
   "datasheets": "auto"
  }
 },
 {
  "part": "C75015",
  "name": "C-1000 Yard Hydrant 1.5 ft Bury Depth, Galvanized Pipe, 3/4\" Inlet",
  "desc": "C-1000 Yard Hydrant 1.5 ft Bury Depth, Galvanized Pipe, 3/4\" Inlet The C-1000 Yard Hydrant provides year-round water service in all climates. Features Year-round water service in all climates Adjustable water flow with a lever High-flow option with double bypa",
  "link": "https://www.merrillmfg.com/C75015",
  "uom": "Each",
  "weight": "12",
  "length": "50.5",
  "width": "8.5",
  "height": "3",
  "image": "C751.jpg",
  "images": "",
  "datasheets": 0,
  "spec": [
   "Inlet: 3/4\" NPT in Heavy Casting",
   "Outlet: 3/4\" Hose Thread Adapter",
   "Operating Stem: Stainless Steel Thru Packing",
   "Plunger: Self-Lubricating",
   "Stand Pipe: 1\" Galvanized"
  ],
  "status": {
   "link": "auto",
   "uom": "auto",
   "weight": "auto",
   "length": "auto",
   "width": "auto",
   "height": "auto",
   "image": "auto",
   "spec": "auto",
   "name": "done",
   "desc": "done",
   "images": "auto",
   "datasheets": "auto"
  }
 },
 {
  "part": "C7502",
  "name": "C-1000 Yard Hydrant 2 ft Bury Depth, Galvanized Pipe, 3/4\" Inlet",
  "desc": "C-1000 Yard Hydrant 2 ft Bury Depth, Galvanized Pipe, 3/4\" Inlet The C-1000 Yard Hydrant provides year-round water service in all climates. Features Year-round water service in all climates Adjustable water flow with a lever High-flow option with double bypass",
  "link": "https://www.merrillmfg.com/C7502",
  "uom": "Each",
  "weight": "13",
  "length": "56.5",
  "width": "8.5",
  "height": "3",
  "image": "C751.jpg",
  "images": "",
  "datasheets": 0,
  "spec": [
   "Inlet: 3/4\" NPT in Heavy Casting",
   "Outlet: 3/4\" Hose Thread Adapter",
   "Operating Stem: Stainless Steel Thru Packing",
   "Plunger: Self-Lubricating",
   "Stand Pipe: 1\" Galvanized"
  ],
  "status": {
   "link": "auto",
   "uom": "auto",
   "weight": "auto",
   "length": "conflict",
   "width": "auto",
   "height": "auto",
   "image": "auto",
   "spec": "auto",
   "name": "decide",
   "desc": "decide",
   "images": "auto",
   "datasheets": "auto"
  }
 },
 {
  "part": "C7503",
  "name": "C-1000 Yard Hydrant 3 ft Bury Depth, Galvanized Pipe, 3/4\" Inlet",
  "desc": "C-1000 Yard Hydrant 3 ft Bury Depth, Galvanized Pipe, 3/4\" Inlet The C-1000 Yard Hydrant provides year-round water service in all climates. Features Year-round water service in all climates Adjustable water flow with a lever High-flow option with double bypass",
  "link": "https://www.merrillmfg.com/C7503",
  "uom": "Each",
  "weight": "15",
  "length": "68.5",
  "width": "8.5",
  "height": "3",
  "image": "C751.jpg",
  "images": "",
  "datasheets": 0,
  "spec": [
   "Inlet: 3/4\" NPT in Heavy Casting",
   "Outlet: 3/4\" Hose Thread Adapter",
   "Operating Stem: Stainless Steel Thru Packing",
   "Plunger: Self-Lubricating",
   "Stand Pipe: 1\" Galvanized"
  ],
  "status": {
   "link": "auto",
   "uom": "auto",
   "weight": "auto",
   "length": "auto",
   "width": "auto",
   "height": "auto",
   "image": "auto",
   "spec": "auto",
   "name": "decide",
   "desc": "decide",
   "images": "auto",
   "datasheets": "auto"
  }
 },
 {
  "part": "C7504",
  "name": "C-1000 Yard Hydrant 4 ft Bury Depth, Galvanized Pipe, 3/4\" Inlet",
  "desc": "C-1000 Yard Hydrant 4 ft Bury Depth, Galvanized Pipe, 3/4\" Inlet The C-1000 Yard Hydrant provides year-round water service in all climates. Features Year-round water service in all climates Adjustable water flow with a lever High-flow option with double bypass",
  "link": "https://www.merrillmfg.com/C7504",
  "uom": "Each",
  "weight": "17",
  "length": "80.5",
  "width": "8.5",
  "height": "3",
  "image": "C751.jpg",
  "images": "",
  "datasheets": 0,
  "spec": [
   "Inlet: 3/4\" NPT in Heavy Casting",
   "Outlet: 3/4\" Hose Thread Adapter",
   "Operating Stem: Stainless Steel Thru Packing",
   "Plunger: Self-Lubricating",
   "Stand Pipe: 1\" Galvanized"
  ],
  "status": {
   "link": "auto",
   "uom": "auto",
   "weight": "empty",
   "length": "auto",
   "width": "auto",
   "height": "auto",
   "image": "auto",
   "spec": "auto",
   "name": "decide",
   "desc": "decide",
   "images": "auto",
   "datasheets": "auto"
  }
 },
 {
  "part": "C7505",
  "name": "C-1000 Yard Hydrant 5 ft Bury Depth, Galvanized Pipe, 3/4\" Inlet",
  "desc": "C-1000 Yard Hydrant 5 ft Bury Depth, Galvanized Pipe, 3/4\" Inlet The C-1000 Yard Hydrant provides year-round water service in all climates. Features Year-round water service in all climates Adjustable water flow with a lever High-flow option with double bypass",
  "link": "https://www.merrillmfg.com/C7505",
  "uom": "Each",
  "weight": "19",
  "length": "92.5",
  "width": "8.5",
  "height": "3",
  "image": "C751.jpg",
  "images": "",
  "datasheets": 0,
  "spec": [
   "Inlet: 3/4\" NPT in Heavy Casting",
   "Outlet: 3/4\" Hose Thread Adapter",
   "Operating Stem: Stainless Steel Thru Packing",
   "Plunger: Self-Lubricating",
   "Stand Pipe: 1\" Galvanized"
  ],
  "status": {
   "link": "auto",
   "uom": "auto",
   "weight": "auto",
   "length": "auto",
   "width": "auto",
   "height": "auto",
   "image": "auto",
   "spec": "auto",
   "name": "decide",
   "desc": "decide",
   "images": "decide",
   "datasheets": "auto"
  }
 },
 {
  "part": "C7506",
  "name": "C-1000 Yard Hydrant 6 ft Bury Depth, Galvanized Pipe, 3/4\" Inlet",
  "desc": "C-1000 Yard Hydrant 6 ft Bury Depth, Galvanized Pipe, 3/4\" Inlet The C-1000 Yard Hydrant provides year-round water service in all climates. Features Year-round water service in all climates Adjustable water flow with a lever High-flow option with double bypass",
  "link": "https://www.merrillmfg.com/C7506",
  "uom": "Each",
  "weight": "21",
  "length": "104.5",
  "width": "8.5",
  "height": "3",
  "image": "C751.jpg",
  "images": "",
  "datasheets": 0,
  "spec": [
   "Inlet: 3/4\" NPT in Heavy Casting",
   "Outlet: 3/4\" Hose Thread Adapter",
   "Operating Stem: Stainless Steel Thru Packing",
   "Plunger: Self-Lubricating",
   "Stand Pipe: 1\" Galvanized"
  ],
  "status": {
   "link": "auto",
   "uom": "auto",
   "weight": "auto",
   "length": "auto",
   "width": "auto",
   "height": "auto",
   "image": "auto",
   "spec": "auto",
   "name": "decide",
   "desc": "decide",
   "images": "auto",
   "datasheets": "auto"
  }
 },
 {
  "part": "C7507",
  "name": "C-1000 Yard Hydrant 7 ft Bury Depth, Galvanized Pipe, 3/4\" Inlet",
  "desc": "C-1000 Yard Hydrant 7 ft Bury Depth, Galvanized Pipe, 3/4\" Inlet The C-1000 Yard Hydrant provides year-round water service in all climates. Features Year-round water service in all climates Adjustable water flow with a lever High-flow option with double bypass",
  "link": "https://www.merrillmfg.com/C7507",
  "uom": "Each",
  "weight": "23",
  "length": "116.5",
  "width": "8.5",
  "height": "3",
  "image": "C751.jpg",
  "images": "",
  "datasheets": 0,
  "spec": [
   "Inlet: 3/4\" NPT in Heavy Casting",
   "Outlet: 3/4\" Hose Thread Adapter",
   "Operating Stem: Stainless Steel Thru Packing",
   "Plunger: Self-Lubricating",
   "Stand Pipe: 1\" Galvanized"
  ],
  "status": {
   "link": "auto",
   "uom": "auto",
   "weight": "auto",
   "length": "auto",
   "width": "auto",
   "height": "auto",
   "image": "auto",
   "spec": "auto",
   "name": "decide",
   "desc": "decide",
   "images": "auto",
   "datasheets": "auto"
  }
 },
 {
  "part": "C7508",
  "name": "C-1000 Yard Hydrant 8 ft Bury Depth, Galvanized Pipe, 3/4\" Inlet",
  "desc": "C-1000 Yard Hydrant 8 ft Bury Depth, Galvanized Pipe, 3/4\" Inlet The C-1000 Yard Hydrant provides year-round water service in all climates. Features Year-round water service in all climates Adjustable water flow with a lever High-flow option with double bypass",
  "link": "https://www.merrillmfg.com/C7508",
  "uom": "Each",
  "weight": "25",
  "length": "128.5",
  "width": "8.5",
  "height": "3",
  "image": "C751.jpg",
  "images": "",
  "datasheets": 0,
  "spec": [
   "Inlet: 3/4\" NPT in Heavy Casting",
   "Outlet: 3/4\" Hose Thread Adapter",
   "Operating Stem: Stainless Steel Thru Packing",
   "Plunger: Self-Lubricating",
   "Stand Pipe: 1\" Galvanized"
  ],
  "status": {
   "link": "auto",
   "uom": "auto",
   "weight": "auto",
   "length": "auto",
   "width": "auto",
   "height": "auto",
   "image": "auto",
   "spec": "auto",
   "name": "decide",
   "desc": "decide",
   "images": "auto",
   "datasheets": "auto"
  }
 },
 {
  "part": "C7510",
  "name": "C-1000 Yard Hydrant 10 ft Bury Depth, Galvanized Pipe, 3/4\" Inlet",
  "desc": "C-1000 Yard Hydrant 10 ft Bury Depth, Galvanized Pipe, 3/4\" Inlet The C-1000 Yard Hydrant provides year-round water service in all climates. Features Year-round water service in all climates Adjustable water flow with a lever High-flow option with double bypas",
  "link": "https://www.merrillmfg.com/C7510",
  "uom": "Each",
  "weight": "29",
  "length": "152.5",
  "width": "8.5",
  "height": "3",
  "image": "C751.jpg",
  "images": "",
  "datasheets": 0,
  "spec": [
   "Inlet: 3/4\" NPT in Heavy Casting",
   "Outlet: 3/4\" Hose Thread Adapter",
   "Operating Stem: Stainless Steel Thru Packing",
   "Plunger: Self-Lubricating",
   "Stand Pipe: 1\" Galvanized"
  ],
  "status": {
   "link": "auto",
   "uom": "auto",
   "weight": "auto",
   "length": "auto",
   "width": "auto",
   "height": "auto",
   "image": "auto",
   "spec": "auto",
   "name": "decide",
   "desc": "decide",
   "images": "auto",
   "datasheets": "auto"
  }
 },
 {
  "part": "DH9999X",
  "notFound": true,
  "name": "",
  "desc": "",
  "status": {}
 }
];
