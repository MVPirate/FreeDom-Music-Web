import { useVisual } from "../stores/visual";
import {
  Waves,
  CloudDownload,
  SlidersHorizontal,
  Radio,
  MonitorSmartphone,
} from "lucide-react";
import { Glass } from "../wave/Glass";
export function Benefits({ active }: { active: boolean }) {
  const settings=useVisual(s=>s.settings);
  return (
    <>
      <section className="hero">
        <Glass mode="ambient" settings={{...settings,speed:Math.min(settings.speed,10)}} />
        <div>
          <small>{active ? "ТВОЙ ТАРИФ" : "ВОЗМОЖНОСТИ ПОДПИСКИ"}</small>
          <h1>FreeDom Premium</h1>
          <p>Больше свободы в звучании</p>
        </div>
      </section>
      <div className="grid">
        {(
          [
            [
              SlidersHorizontal,
              "Эквалайзер",
              "Настраивай пять частот и сохраняй свои пресеты.",
              active ? "Доступно" : "Premium",
            ],
            [
              Waves,
              "Волна 2.0",
              "Подбор музыки с учётом звучания и твоих предпочтений.",
              "Закрытый тест",
            ],
            [
              Radio,
              "По настроению",
              "Выбор характера музыки для своей Волны.",
              "В планах",
            ],
            [
              CloudDownload,
              "Без интернета",
              "Треки, альбомы и плейлисты внутри приложения.",
              "В планах",
            ],
            [
              MonitorSmartphone,
              "Одна подписка",
              "Единый тариф для всех поддерживаемых устройств.",
              "В развитии",
            ],
          ] as const
        ).map(([Icon, title, desc, label]) => (
          <article key={title}>
            <Icon />
            <small>{label}</small>
            <h3>{title}</h3>
            <p>{desc}</p>
          </article>
        ))}
      </div>
    </>
  );
}
