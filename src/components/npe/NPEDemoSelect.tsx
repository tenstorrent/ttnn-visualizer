// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC

import { Button, ButtonVariant, MenuItem } from '@blueprintjs/core';
import { IconNames } from '@blueprintjs/icons';
import { ItemRenderer, Select } from '@blueprintjs/select';
import { NPEData } from '../../model/NPEModel';
import npeDemoDataSinglechip from '../../assets/data/npe-demo-single.json';
import npeDemoDataMultichip from '../../assets/data/npe-demo-multi.json';
import { convertLinkDemand } from '../../functions/npeLinkDemand';

enum NPEDemo {
    SINGLE_CHIP = 'singlechip',
    MULTI_CHIP = 'multichip',
}

export interface NPEDemoData {
    reportFile: NPEDemo;
    label: string;
    data: NPEData;
}

const NPE_DEMO_DATA: NPEDemoData[] = [
    {
        reportFile: NPEDemo.SINGLE_CHIP,
        data: npeDemoDataSinglechip as unknown as NPEData,
        label: 'NPE single chip demo',
    },
    {
        reportFile: NPEDemo.MULTI_CHIP,
        data: npeDemoDataMultichip as unknown as NPEData,
        label: 'NPE multichip demo',
    },
];

interface NPEDemoSelectProps {
    selectedDemo: NPEDemoData | null;
    setSelectedDemo: (demo: NPEDemoData | null) => void;
    setDemoData: (data: NPEData | null) => void;
    onDemoSelected: () => void;
}

const NPEDemoSelect = ({ selectedDemo, setSelectedDemo, setDemoData, onDemoSelected }: NPEDemoSelectProps) => {
    const renderItem: ItemRenderer<NPEDemoData> = (item, { handleClick, modifiers }) => (
        <div
            className='folder-picker-menu-item'
            key={item.reportFile}
        >
            <MenuItem
                text={item.label}
                active={item.reportFile === selectedDemo?.reportFile}
                roleStructure='listoption'
                disabled={modifiers.disabled}
                onClick={handleClick}
                icon={IconNames.SAVED}
            />
        </div>
    );

    return (
        <Select
            items={NPE_DEMO_DATA}
            itemRenderer={renderItem}
            noResults={
                <MenuItem
                    disabled
                    text='No results.'
                    roleStructure='listoption'
                />
            }
            onItemSelect={(item) => {
                onDemoSelected();
                // The open demo keeps its data, as new data would reset the view.
                if (item.reportFile !== selectedDemo?.reportFile) {
                    setSelectedDemo(item);
                    // A copy, so a demo picked again is not converted twice.
                    setDemoData(convertLinkDemand(structuredClone(item.data)));
                }
            }}
        >
            {selectedDemo ? (
                <Button
                    className='folder-picker-button'
                    text={selectedDemo.label}
                    alignText='start'
                    icon={IconNames.SAVED}
                    endIcon={IconNames.CARET_DOWN}
                    variant={ButtonVariant.OUTLINED}
                />
            ) : (
                <Button
                    className='folder-picker-button'
                    text='Select a demo NPE report'
                    alignText='start'
                    icon={IconNames.DOCUMENT_OPEN}
                    endIcon={IconNames.CARET_DOWN}
                    variant={ButtonVariant.OUTLINED}
                />
            )}
        </Select>
    );
};

export default NPEDemoSelect;
